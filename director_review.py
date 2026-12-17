"""Versioned review takes and QA state. Keys are always scoped to plugin/voice/stem."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
from uuid import uuid4

import director_audio as da
import director_cast as cast
from voice_profiles import VoiceProfile, VoiceProfileStore
import mo2_pipeline as pipe
from utils import PROJECT_ROOT, make_voice_key

log = logging.getLogger(__name__)
LIBRARY = PROJECT_ROOT / "VoicePackStorage" / "reviews"
STATUS = ("pending", "approved", "rework")
OVERRIDES = (pipe.TEXT_OVERRIDES_FILENAME, pipe.STYLE_OVERRIDES_FILENAME,
             pipe.SPLICE_OVERRIDES_FILENAME, pipe.SPLICE_TAIL_OVERRIDES_FILENAME, cast.EMOTIONS, da.TRIMS)


def library(root):
    return LIBRARY / da.digest(str(Path(root).resolve()).casefold())[:24]


def _snapshot(root, key):
    return dict(overrides={name: da.read_json(root/name).get(key) for name in OVERRIDES},
                manifest=da.read_json(root/"generation_manifest.json").get("entries", {}).get(key))


def _restore(root, key, meta):
    for name in OVERRIDES:
        values = da.read_json(root/name)
        value = meta["overrides"].get(name)
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
        da.save_json(root/name, values)
    path = root/"generation_manifest.json"
    data = da.read_json(path)
    entries = data.setdefault("entries", {})
    if meta["manifest"] is None:
        entries.pop(key, None)
    else:
        entries[key] = meta["manifest"]
    da.save_json(path, data)


def _new_revision(directory, key, kind):
    revision = directory / uuid4().hex
    revision.mkdir(parents=True)
    return revision, dict(id=revision.name, key=key, kind=kind,
                          date=datetime.now(timezone.utc).isoformat(timespec="seconds"))


def _finish(path, info):
    info["hash"] = da.fingerprint(path/"voice.fuz")
    da.save_json(path/"take.json", info)


def _versions(directory):
    for meta_path in directory.glob("*/take.json"):
        meta = da.read_json(meta_path)
        fuz = meta_path.parent/"voice.fuz"
        if fuz.is_file() and meta_path.parent.name == meta.get("id"):
            yield meta, fuz


def _index(root, keys):
    voice = root/"sound"/"voice"
    files = pipe.installed_files(voice, keys)
    if files is None:
        files = voice.glob("*/*/*.fuz")
    return {make_voice_key(f.parent.parent.name, f.parent.name, f.stem): f
            for f in files if f.resolve().is_relative_to(voice.resolve())}


def _switch(root, key, current, directory, take_id):
    record = next(((i, f) for i, f in _versions(directory) if i["id"] == take_id), None)
    if not record:
        raise ValueError("版本不存在")
    target, path = record
    if target["key"] != key or da.fingerprint(path) != target["hash"]:
        raise ValueError("版本校验失败")
    if not pipe.inspect_fuz_header(path)["has_lip"]:
        raise ValueError("版本缺少口型")
    backup, info = _new_revision(directory, key, "history")
    info.update(_snapshot(root, key))
    info["text"] = info["overrides"].get(OVERRIDES[0]) or (info["manifest"] or {}).get("text", "")
    da.atomic_write(backup/"voice.fuz", current.read_bytes())
    _finish(backup, info)
    try:
        _restore(root, key, target)
        da.atomic_write(current, path.read_bytes())
    except BaseException:
        _restore(root, key, info)
        raise


def _take(root, key, current, directory, draft, engine):
    plugin, vt, stem = current.parent.parent.name, current.parent.name, current.stem
    src = pipe.resolve_source_path(pipe.load_source_map(root), plugin, vt, stem)
    if not src or not Path(src).is_file():
        raise ValueError("未找到原声")
    text = (draft.get("text") or "").strip()
    cleaned, _, pure = pipe.extract_stage_directions(text)
    if not cleaned or pure:
        raise ValueError("朗读稿中没有可配音台词")
    tmp, info = _new_revision(directory, key, "candidate")
    style = draft.get("style")
    pre, tail = (float(draft.get(k) or 0) for k in ("prefix", "tail"))
    pipe.regenerate_single_file(
        stem=stem, voice_type=vt, plugin=plugin, source_path=Path(src), new_text=text,
        output_mod_dir=root, engine_name=engine, style_override=style, splice_prefix_sec=pre,
        splice_tail_from_sec=tail, take_dir=tmp, acting_slot=draft.get("emotion", ""),
        trim_tail=bool(draft.get("trim_tail")) and not tail)
    info.update(text=text, overrides=dict(zip(OVERRIDES, [text, style, pre or None, tail or None,
                                                        draft.get("emotion") or None,
                                                        True if draft.get("trim_tail") and not tail else None])),
                manifest=da.read_json(tmp/"entry.json"))
    _finish(tmp, info)
    return info["id"]


def is_revision(row, path):
    """Whether the file at `path` is the recording that `row` was read from."""
    return _identity(row, path) == row["revision"]


def _identity(row, path=None):
    return da.digest([da.fingerprint(path or row["fuz_path"]), row["spoken_text"], row["splice_prefix_sec"],
                      row["splice_tail_from_sec"]])


def _edit_profile(root, row, current, action, entry):
    store = VoiceProfileStore.load(root)
    plugin, vt = row["plugin"], row["voice_type"]
    profile = VoiceProfile.from_dict(store.resolve(plugin, vt).to_dict())
    if action == "bind":
        cast.capture(profile, entry["slot"], row, current)
    elif action == "unbind":
        slot = entry["slot"]
        if slot not in cast.SLOTS:
            raise ValueError("无效参考")
        profile.acting_refs.pop(slot, None)
    elif action == "cast":
        cast.configure(profile, entry["settings"])
    elif action == "pronounce":
        name = entry["name"].strip()
        reading = entry["reading"].strip()
        if not name or len(name) > 80 or len(reading) > 120:
            raise ValueError("请检查专名或朗读替换")
        if reading:
            store.pronunciation_overrides[name] = reading
        else:
            store.pronunciation_overrides.pop(name, None)
        store.save()
        return
    store.set_profile(plugin, vt, profile)
    store.save()


def enrich(root, rows):
    base = library(root)
    profiles = VoiceProfileStore.load(root)
    emotions = da.read_json(root/cast.EMOTIONS)
    trims = da.read_json(root/da.TRIMS)
    for row in rows:
        key = row["key"]
        directory = base / da.digest(key)
        state = da.read_json(directory/"review.json")
        row["revision"] = _identity(row)
        if state.get("revision") != row["revision"]:
            state = {}
        prof = profiles.resolve(row["plugin"], row["voice_type"])
        row["cast"] = {k: getattr(prof, k) for k in (*cast.CONTROLS, "acting_refs")}
        row["emotion"] = emotions.get(key, "")
        row["trim_tail"] = bool(trims.get(key))
        row["review"] = state.get("review", "pending")
        row["draft"] = state.get("draft")
        row["takes"] = sorted(
            [dict(id=i["id"], kind=i["kind"], date=i["date"], text=i["text"], path=str(p))
             for i, p in _versions(directory)], key=lambda i: i["date"], reverse=True)
        cache = da.read_json(directory/"quality.json")
        if cache.get("revision") == row["revision"] and not row.get("timing"):
            row.update(cache["analysis"])
            da.refresh_ending(row)
        timbre = da.read_json(directory/"timbre.json")
        if timbre.get("revision") == row["revision"]:
            row.update(timbre["data"])
            cast.flag_pitch(row, prof)
            if timbre["drift"] and "speaker_drift" not in row["flags"]:
                row["flags"].append("speaker_drift")
                row["suspicion_score"] += cast.drift_weight(row)
    return sorted(rows, key=lambda r: -r["suspicion_score"])


def scan(root, mode, keys=None, progress=None, csv=None):
    rows = pipe.inspect_output_qa(
        root, csv_path=csv, limit=0, allowed_keys=keys, decode_audio_stats=mode != "voices",
        transcribe=mode == "asr", progress=progress if mode != "voices" else None)
    if mode == "voices":
        cast.audit_voices(root, rows, progress)
        for row in rows:
            path = library(root) / da.digest(row["key"]) / "timbre.json"
            fields = ("pitch_hz", "speaker_similarity", "speaker_skip")
            da.save_json(path, dict(revision=_identity(row), drift="speaker_drift" in row["flags"],
                                    data={k: row[k] for k in fields if k in row}))
        return rows
    for row in rows:
        path = library(root) / da.digest(row["key"]) / "quality.json"
        existing = da.read_json(path)
        revision = _identity(row)
        if existing.get("revision") == revision and mode != "asr" and "asr_text" in existing["analysis"]:
            continue
        fields = ("acoustics", "suspicion_score", "flags", "qa_flags", "timing", "asr_text",
                  "asr_error", "syllable_error", "differences", "asr_flags")
        da.save_json(path, dict(revision=revision, analysis={k: row[k] for k in fields if k in row}))
    return rows


def perform(root, payload, engine, progress=None):
    """Batch rework creates isolated versions. Only an explicit switch installs a take."""
    root = Path(root).resolve()
    action = payload["action"]
    entries = payload.get("entries", [])
    if action in ("asr", "analyse", "voices"):
        selected = {e["key"] for e in entries} if entries else None
        return {"analysed": len(scan(root, action, selected, progress, payload.get("csv_path")))}
    profile_ops = ("bind", "unbind", "cast", "pronounce")
    if action not in ("review", "candidate", "switch", *profile_ops) or not entries:
        raise ValueError("无效的导演操作")
    selected = {e["key"] for e in entries}
    index = _index(root, selected)
    rows = {r["key"]: r for r in pipe.inspect_output_qa(root, allowed_keys=selected, limit=0)}
    errors, completed = [], []
    for n, entry in enumerate(entries, 1):
        key = entry["key"]
        try:
            current = index[key]
            row = rows[key]
            stamp = _identity(row)
            if stamp != entry.get("revision"):
                raise ValueError("语音已经变更，请刷新后重试")
            directory = library(root)/da.digest(key)
            status = entry.get("review", "pending")
            if status not in STATUS:
                raise ValueError("复核状态无效")
            draft = entry.get("draft")
            if action == "candidate":
                count = int(payload.get("count", 1))
                if count not in (1, 2, 3):
                    raise ValueError("每句可生成 1 到 3 个候选")
                for _ in range(count):
                    _take(root, key, current, directory, draft, engine)
                status = "rework"
            if action in profile_ops:
                _edit_profile(root, row, current, action, entry)
            elif action == "switch":
                _switch(root, key, current, directory, entry["take"])
                (directory/"review.json").unlink(missing_ok=True)
            else:
                da.save_json(directory/"review.json", dict(revision=stamp, review=status, draft=draft))
            completed.append(key)
        except Exception as exc:
            log.exception("Review failed: %s", key)
            errors.append({"key": key, "message": str(exc)})
        if progress:
            progress(n, len(entries))
    return dict(completed=completed, errors=errors)
