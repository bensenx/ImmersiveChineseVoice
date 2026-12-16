"""Agent-First CLI Controller for Immersive Chinese Voice (`icv_ctl.py`).

Exposes the exact same core backend and state files (`voice_profiles.json`,
`user_selections.json`, `text_overrides.json`, `generation_manifest.json`) used
by `web_ui.py` as deterministic JSON subcommands.

Designed to be driven by Antigravity (using Gemini's native audio `read_file`
to listen to decoded `.wav` previews/auditions/QA outliers) via the workspace
skill `.agents/skills/skyrim-voice-director/SKILL.md`, or by any CLI/Agent user.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import logging
import sys
from pathlib import Path

from audio_fx import (
    analyze_wav_acoustics,
    detect_leading_burst_split,
    is_likely_nonverbal_combat,
)
from filter_logic import (
    BLOCKED_TEXTS,
    detect_text_anomalies,
    diagnose_tts_script_line,
    load_blocklist,
    should_skip_voice,
)
from job_lock import Job, JobBusy
from mo2_integration.csv_sync import sync_selections_to_csv
from mo2_integration.user_selections import SelectionReason, UserSelections
from mo2_pipeline import (
    OUTPUT_MOD_NAME,
    audition_voice_profile,
    build_work_list,
    filter_completed,
    inspect_output_qa,
    load_source_map,
    pack_output_archive,
    regenerate_single_file,
    repair_missing_fuz_lips,
    resolve_mod_owned_voice_keys,
    resolve_source_path,
    run_generation,
    save_splice_override,
    save_splice_tail_override,
    save_style_override,
    save_text_override,
)
from tts_engine import DEFAULT_ENGINE
from utils import PROJECT_ROOT, convert_audio_to_wav, make_voice_key
from voice_design import (
    DesignedVoiceStore,
    cast_voice_candidates,
    get_voice_archetype,
    list_voice_archetypes,
)
from voice_profiles import VoiceProfile, VoiceProfileStore
from web_ui import _build_scan_payload, _resolve_engine, run_system_doctor
import whitelist_logic as _wl
from whitelist_logic import is_in_whitelist

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)


def _emit(payload: dict, exit_code: int = 0) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()
    return exit_code


def _output_dir(mo2_path: str | Path) -> Path:
    return Path(mo2_path) / "mods" / OUTPUT_MOD_NAME


def cmd_doctor(_args: argparse.Namespace) -> int:
    return _emit({"ok": True, **run_system_doctor()})


def cmd_scan(args: argparse.Namespace) -> int:
    payload = _build_scan_payload(Path(args.mo2), args.csv or None)
    return _emit({"ok": True, **payload})


def cmd_speakers(args: argparse.Namespace) -> int:
    mo2 = Path(args.mo2)
    out_dir = _output_dir(mo2)
    work = build_work_list(
        mo2_root=mo2,
        csv_path=args.csv or None,
        selected_mod_names=args.mods or [],
        selected_vanilla_bsas=args.vanilla_bsas or [],
        selected_bsa_mod_names=args.bsa_mods or [],
        selected_dbvo_mod_names=args.dbvo_mods or [],
        selected_fx_mod_names=args.fx_mods or [],
        apply_legacy_filter=True,
    )
    store = VoiceProfileStore.load(out_dir)
    grouped: dict[tuple[str, str], list] = defaultdict(list)
    for w in work:
        grouped[(w.plugin.lower(), w.voice_type.lower())].append(w)

    decode_dir = PROJECT_ROOT / "Temp" / "agent_speakers"
    if args.decode_samples:
        decode_dir.mkdir(parents=True, exist_ok=True)

    speakers = []
    for (_plg_l, _vt_l), items in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0][0], kv[0][1])):
        plugin, vt = items[0].plugin, items[0].voice_type
        prof = store.resolve(plugin, vt)
        samples = []
        # Pick up to 3 diverse length samples (short, medium, long)
        ordered = sorted(items, key=lambda i: len(i.chinese_text))
        indices = sorted({0, len(ordered) // 2, len(ordered) - 1}) if ordered else []
        for idx in indices:
            it = ordered[idx]
            wav_preview = ""
            acoustics = None
            if args.decode_samples:
                target_wav = decode_dir / f"{plugin}_{vt}_{it.stem}.wav"
                if convert_audio_to_wav(it.source_path, target_wav, temp_dir=decode_dir):
                    wav_preview = str(target_wav)
                    acoustics = analyze_wav_acoustics(target_wav)
            samples.append({
                "key": it.key,
                "stem": it.stem,
                "chinese_text": it.chinese_text,
                "english_text": it.english_text,
                "source_path": str(it.source_path),
                "decoded_wav": wav_preview,
                "acoustics": acoustics,
            })

        speakers.append({
            "plugin": plugin,
            "voice_type": vt,
            "line_count": len(items),
            "profile": prof.to_dict(),
            "samples": samples,
        })

    return _emit({"ok": True, "speaker_count": len(speakers), "speakers": speakers})


def cmd_audit_candidates(args: argparse.Namespace) -> int:
    """Surface borderline tone-words, stage-bracketed lines, and ultra-short barks
    with optional decoded `.wav` paths so Antigravity can listen via `read_file`.
    """
    mo2 = Path(args.mo2)
    out_dir = _output_dir(mo2)
    user_sel = UserSelections.load_or_create(out_dir / "user_selections.json")

    work = build_work_list(
        mo2_root=mo2,
        csv_path=args.csv or None,
        selected_mod_names=args.mods or [],
        selected_vanilla_bsas=args.vanilla_bsas or [],
        selected_bsa_mod_names=args.bsa_mods or [],
        selected_dbvo_mod_names=args.dbvo_mods or [],
        selected_fx_mod_names=args.fx_mods or [],
        user_selections=None,
        apply_legacy_filter=False,
    )

    BLOCKED_TEXTS.clear()
    load_blocklist()
    _wl._WHITELIST_DATA = None
    _wl.load_whitelist()

    audit_dir = PROJECT_ROOT / "Temp" / "agent_audit"
    if args.decode_ambiguous:
        audit_dir.mkdir(parents=True, exist_ok=True)

    flagged = []
    for w in work:
        whitelisted = is_in_whitelist(w.stem, w.voice_type, w.plugin)
        f_skip, f_reason, _ = should_skip_voice(
            w.stem, w.raw_chinese_text or w.chinese_text, w.voice_type, w.chinese_text
        )
        reasons: list[str] = []
        if f_skip and not whitelisted:
            reasons.append(f"filter:{f_reason}")
        if w.stage_notes:
            reasons.append(f"stage_notes:{'/'.join(w.stage_notes)}")
        reasons.extend(detect_text_anomalies(w.raw_chinese_text or "", w.chinese_text or ""))
        pitfalls = diagnose_tts_script_line(w.raw_chinese_text or "", w.chinese_text or "", w.stem)
        for pf in pitfalls:
            tag = f"pitfall:{pf['code']}"
            if tag not in reasons:
                reasons.append(tag)
        if len(w.chinese_text) <= 3:
            reasons.append("very_short_text")

        if not reasons:
            continue

        decoded_wav = ""
        acoustics = None
        suggested_splice_sec = None
        if args.decode_ambiguous and len(flagged) < args.limit:
            wav_p = audit_dir / f"{w.plugin}_{w.voice_type}_{w.stem}.wav"
            if convert_audio_to_wav(w.source_path, wav_p, temp_dir=audit_dir):
                decoded_wav = str(wav_p)
                acoustics = analyze_wav_acoustics(wav_p)
                nonverbal, nv_reason = is_likely_nonverbal_combat(acoustics, w.stem, w.chinese_text)
                if nonverbal:
                    reasons.append(f"acoustic:{nv_reason}")
                if any(r.startswith(("stage_notes:", "leading_interjection:")) for r in reasons):
                    suggested_splice_sec = detect_leading_burst_split(wav_p)

        flagged.append({
            "key": w.key,
            "plugin": w.plugin,
            "voice_type": w.voice_type,
            "stem": w.stem,
            "chinese_text": w.chinese_text,
            "raw_chinese_text": w.raw_chinese_text,
            "english_text": w.english_text,
            "stage_notes": w.stage_notes,
            "suggested_splice_sec": suggested_splice_sec,
            "user_skipped": user_sel.is_skipped(w.stem, voice_type=w.voice_type, plugin=w.plugin),
            "user_forced": user_sel.is_force_generated(w.stem, voice_type=w.voice_type, plugin=w.plugin),
            "reasons": reasons,
            "script_pitfalls": pitfalls,
            "source_path": str(w.source_path),
            "decoded_wav": decoded_wav,
            "acoustics": acoustics,
        })
        if len(flagged) >= args.limit:
            break

    return _emit({
        "ok": True,
        "total_scanned": len(work),
        "flagged_count": len(flagged),
        "items": flagged,
    })


def cmd_lines(args: argparse.Namespace) -> int:
    """List all dialogue lines of selected mods for full-script localization & typo review."""
    mo2 = Path(args.mo2)
    out_dir = _output_dir(mo2)
    user_sel = UserSelections.load_or_create(out_dir / "user_selections.json")
    work = build_work_list(
        mo2_root=mo2,
        csv_path=args.csv or None,
        selected_mod_names=args.mods or [],
        selected_vanilla_bsas=args.vanilla_bsas or [],
        selected_bsa_mod_names=args.bsa_mods or [],
        selected_dbvo_mod_names=args.dbvo_mods or [],
        selected_fx_mod_names=args.fx_mods or [],
        user_selections=user_sel,
        apply_legacy_filter=not args.include_filtered,
    )
    rows = []
    for w in work[: args.limit] if args.limit > 0 else work:
        rows.append({
            "key": w.key,
            "plugin": w.plugin,
            "voice_type": w.voice_type,
            "stem": w.stem,
            "chinese_text": w.chinese_text,
            "raw_chinese_text": w.raw_chinese_text,
            "english_text": w.english_text,
            "stage_notes": w.stage_notes,
            "splice_prefix_sec": w.splice_prefix_sec,
            "splice_tail_from_sec": w.splice_tail_from_sec,
            "style_override": w.style_override,
            "script_pitfalls": diagnose_tts_script_line(w.raw_chinese_text or "", w.chinese_text or "", w.stem),
            "source_path": str(w.source_path),
        })
    return _emit({"ok": True, "count": len(rows), "total": len(work), "items": rows})


def cmd_set_profile(args: argparse.Namespace) -> int:
    out_dir = _output_dir(args.mo2)
    store = VoiceProfileStore.load(out_dir)
    base = store.default_profile if args.default else store.resolve(args.plugin, args.voice_type)
    import director_cast as cast
    profile = VoiceProfile.from_dict(base.to_dict())
    cast.configure(profile, {k: getattr(args, k) for k in cast.CONTROLS if getattr(args, k, None) is not None})
    data = profile.to_dict()

    if args.engine is not None:
        data["engine"] = args.engine
    if args.ref_mode is not None:
        data["reference_mode"] = args.ref_mode
    if args.designed_voice is not None:
        data["designed_voice_id"] = args.designed_voice
        if args.ref_mode is None and args.designed_voice:
            data["reference_mode"] = "designed"
    if args.custom_ref is not None:
        data["custom_ref_path"] = args.custom_ref
    if args.cloning_mode is not None:
        data["cloning_mode"] = args.cloning_mode
    if args.bank_stems is not None:
        data["custom_bank_stems"] = list(args.bank_stems)
    if args.control is not None:
        data["control"] = args.control
    if args.cfg is not None:
        data["cfg_value"] = float(args.cfg)
    if args.steps is not None:
        data["inference_timesteps"] = int(args.steps)
    if args.emo_alpha is not None:
        data["emotion_alpha"] = float(args.emo_alpha)
    if args.emo_vector is not None:
        data["emo_vector"] = [float(x) for x in args.emo_vector]
    if args.speed_mode is not None:
        data["speed_mode"] = args.speed_mode
    if args.speed is not None:
        data["speed"] = float(args.speed)
    if args.fx is not None:
        data["fx_preset"] = args.fx
    if args.reverb_mix is not None:
        data["reverb_mix"] = float(args.reverb_mix)
    if args.spatial_match is not None:
        data["spatial_match"] = bool(args.spatial_match)
    if args.denoise is not None:
        data["denoise"] = bool(args.denoise)
    if args.cn_anchor is not None:
        data["use_cn_anchor"] = bool(args.cn_anchor)
    if args.lufs is not None:
        data["loudness_match"] = bool(args.lufs)

    updated = VoiceProfile.from_dict(data)
    if args.default:
        store.default_profile = updated
    else:
        store.set_profile(args.plugin, args.voice_type, updated)
    store.save()
    return _emit({"ok": True, "profile": updated.to_dict(), "path": str(store.path)})


def cmd_audition(args: argparse.Namespace) -> int:
    mo2 = Path(args.mo2)
    out_dir = _output_dir(mo2)
    store = VoiceProfileStore.load(out_dir)
    prof_data = store.resolve(args.plugin, args.voice_type).to_dict()
    if args.engine is not None:
        prof_data["engine"] = args.engine
    if args.ref_mode is not None:
        prof_data["reference_mode"] = args.ref_mode
    if args.designed_voice is not None:
        prof_data["designed_voice_id"] = args.designed_voice
        if args.ref_mode is None and args.designed_voice:
            prof_data["reference_mode"] = "designed"
    if args.custom_ref is not None:
        prof_data["custom_ref_path"] = args.custom_ref
    if args.cloning_mode is not None:
        prof_data["cloning_mode"] = args.cloning_mode
    if args.control is not None:
        prof_data["control"] = args.control
    if args.cfg is not None:
        prof_data["cfg_value"] = float(args.cfg)
    if args.steps is not None:
        prof_data["inference_timesteps"] = int(args.steps)
    if args.emo_alpha is not None:
        prof_data["emotion_alpha"] = float(args.emo_alpha)
    if args.emo_vector is not None:
        prof_data["emo_vector"] = [float(x) for x in args.emo_vector]
    if args.fx is not None:
        prof_data["fx_preset"] = args.fx
    if args.reverb_mix is not None:
        prof_data["reverb_mix"] = float(args.reverb_mix)
    if args.spatial_match is not None:
        prof_data["spatial_match"] = bool(args.spatial_match)
    if args.denoise:
        prof_data["denoise"] = True
    if args.cn_anchor:
        prof_data["use_cn_anchor"] = True
    if args.lufs:
        prof_data["loudness_match"] = True

    prof = VoiceProfile.from_dict(prof_data)
    src_path = Path(args.source)
    sibling_sources = sorted(
        p for p in src_path.parent.iterdir()
        if p.is_file() and p.suffix.lower() in {".fuz", ".wav", ".xwm"}
    ) if src_path.parent.is_dir() else [src_path]

    res = audition_voice_profile(
        source_path=src_path,
        text=args.text,
        plugin=args.plugin,
        voice_type=args.voice_type,
        output_mod_dir=out_dir,
        profile=prof,
        engine_name=args.engine or _resolve_engine(),
        candidate_sources=sibling_sources,
        tag=args.tag or "agent_trial",
    )
    return _emit(res)


def cmd_set_selection(args: argparse.Namespace) -> int:
    out_dir = _output_dir(args.mo2)
    sel = UserSelections.load_or_create(out_dir / "user_selections.json")
    if args.action == "skip":
        sel.mark_skip(args.stem, voice_type=args.voice_type, plugin=args.plugin, reason=SelectionReason.USER)
    elif args.action == "force":
        sel.mark_force_generate(args.stem, voice_type=args.voice_type, plugin=args.plugin, reason=SelectionReason.USER)
    else:
        sel.clear(args.stem, voice_type=args.voice_type, plugin=args.plugin)
    sel.save()
    sync_selections_to_csv(
        sel,
        special_csv=PROJECT_ROOT / "Output_CN" / "Special.csv",
        whitelist_csv=PROJECT_ROOT / "Input" / "Whitelist.csv",
    )
    return _emit({
        "ok": True,
        "key": make_voice_key(args.plugin, args.voice_type, args.stem),
        "action": args.action,
    })


def cmd_override_text(args: argparse.Namespace) -> int:
    out_dir = _output_dir(args.mo2)
    save_text_override(out_dir, args.stem, args.text, plugin=args.plugin, voice_type=args.voice_type)
    if args.splice_sec is not None:
        save_splice_override(out_dir, args.plugin, args.voice_type, args.stem, float(args.splice_sec))
    if getattr(args, "splice_tail_sec", None) is not None:
        save_splice_tail_override(out_dir, args.plugin, args.voice_type, args.stem, float(args.splice_tail_sec))
    if args.clear_style:
        save_style_override(out_dir, args.plugin, args.voice_type, args.stem, None)
    elif args.style is not None:
        save_style_override(out_dir, args.plugin, args.voice_type, args.stem, args.style)
    return _emit({
        "ok": True,
        "key": make_voice_key(args.plugin, args.voice_type, args.stem),
        "text": args.text,
        "splice_prefix_sec": args.splice_sec,
        "splice_tail_from_sec": getattr(args, "splice_tail_sec", None),
        "style_override": None if args.clear_style else args.style,
    })


def cmd_generate(args: argparse.Namespace) -> int:
    mo2 = Path(args.mo2)
    out_dir = _output_dir(mo2)
    user_sel = UserSelections.load_or_create(out_dir / "user_selections.json")
    work = build_work_list(
        mo2_root=mo2,
        csv_path=args.csv or None,
        selected_mod_names=args.mods or [],
        selected_vanilla_bsas=args.vanilla_bsas or [],
        selected_bsa_mod_names=args.bsa_mods or [],
        selected_dbvo_mod_names=args.dbvo_mods or [],
        selected_fx_mod_names=args.fx_mods or [],
        user_selections=user_sel,
    )
    engine_name = args.engine or _resolve_engine()
    perf = dict(gpu_workers=args.gpu_workers, batch_steps=args.batch_steps)
    todo, skipped = filter_completed(work, out_dir, engine_name=engine_name, perf=perf)
    summary = run_generation(
        work_list=todo,
        output_mod_dir=out_dir,
        perf=perf,
        engine_name=engine_name,
        reference_pool=work,
    )
    summary["skipped_before_run"] = skipped
    summary["output_dir"] = str(out_dir)
    ok = not summary["skipped_error"]
    return _emit({"ok": ok, **summary}, exit_code=0 if ok else 1)


def _resolve_cli_allowed_keys(args: argparse.Namespace) -> set[str] | None:
    mods = getattr(args, "mods", None) or []
    bsa_mods = getattr(args, "bsa_mods", None) or []
    if not mods and not bsa_mods:
        return None
    return resolve_mod_owned_voice_keys(Path(args.mo2), mod_names=mods, bsa_mod_names=bsa_mods)


def cmd_qa(args: argparse.Namespace) -> int:
    mo2 = Path(args.mo2)
    out_dir = _output_dir(mo2)
    allowed_keys = _resolve_cli_allowed_keys(args)
    items = inspect_output_qa(
        out_dir,
        mo2_path=mo2,
        csv_path=getattr(args, "csv", None) or None,
        decode_audio_stats=args.decode or args.decode_all or args.analyse,
        transcribe=args.asr,
        asr_device=args.asr_device,
        check_speakers=args.voiceprint,
        limit=args.top,
        plugins=getattr(args, "plugins", None),
        voice_types=getattr(args, "voice_types", None),
        allowed_keys=allowed_keys,
    )
    if args.decode or args.decode_all:
        qa_dir = PROJECT_ROOT / "Temp" / "agent_qa"
        qa_dir.mkdir(parents=True, exist_ok=True)
        for entry in (items if args.decode_all else items[:25]):
            if entry["suspicion_score"] <= 0 and not args.decode_all:
                continue
            gen_wav = qa_dir / f"{entry['plugin']}_{entry['voice_type']}_{entry['stem']}_gen.wav"
            if convert_audio_to_wav(Path(entry["fuz_path"]), gen_wav, temp_dir=qa_dir):
                entry["decoded_generated_wav"] = str(gen_wav)
            if entry.get("original_path") and Path(entry["original_path"]).exists():
                orig_wav = qa_dir / f"{entry['plugin']}_{entry['voice_type']}_{entry['stem']}_orig.wav"
                if convert_audio_to_wav(Path(entry["original_path"]), orig_wav, temp_dir=qa_dir):
                    entry["decoded_original_wav"] = str(orig_wav)

    return _emit({"ok": True, "count": len(items), "items": items})


def cmd_regen(args: argparse.Namespace) -> int:
    out_dir = _output_dir(args.mo2)
    smap = load_source_map(out_dir)
    src = args.source or resolve_source_path(smap, args.plugin, args.voice_type, args.stem)
    if not src or not Path(src).exists():
        return _emit({"ok": False, "message": f"Missing source audio for {args.stem}"}, exit_code=1)

    style_arg = None if args.clear_style else (args.style if args.style is not None else ...)
    fuz = regenerate_single_file(
        stem=args.stem,
        voice_type=args.voice_type,
        plugin=args.plugin,
        source_path=Path(src),
        new_text=args.text,
        output_mod_dir=out_dir,
        engine_name=args.engine or _resolve_engine(),
        splice_prefix_sec=args.splice_sec,
        splice_tail_from_sec=getattr(args, "splice_tail_sec", None),
        style_override=style_arg,
    )
    return _emit({"ok": True, "fuz_path": str(fuz)})


def cmd_pack(args: argparse.Namespace) -> int:
    out_dir = _output_dir(args.mo2)
    target = (PROJECT_ROOT / "Output_CN" / args.archive_name) if args.archive_name else None
    allowed_keys = _resolve_cli_allowed_keys(args)
    built = pack_output_archive(
        out_dir,
        archive_path=target,
        plugins=args.plugins,
        voice_types=getattr(args, "voice_types", None),
        allowed_keys=allowed_keys,
    )
    return _emit({"ok": True, "archive_path": str(built)})


def cmd_repair_lips(args: argparse.Namespace) -> int:
    mo2 = Path(args.mo2)
    out_dir = _output_dir(mo2)
    allowed_keys = _resolve_cli_allowed_keys(args)
    res = repair_missing_fuz_lips(
        out_dir,
        mo2_path=mo2,
        csv_path=getattr(args, "csv", None) or None,
        plugins=getattr(args, "plugins", None),
        voice_types=getattr(args, "voice_types", None),
        allowed_keys=allowed_keys,
    )
    return _emit(res, exit_code=0 if res.get("ok", True) else 1)


def cmd_design_presets(_args: argparse.Namespace) -> int:
    return _emit({"ok": True, "count": len(list_voice_archetypes()), "archetypes": list_voice_archetypes()})


def cmd_design_voice(args: argparse.Namespace) -> int:
    res = cast_voice_candidates(
        design_prompt=args.prompt or "",
        anchor_text=args.anchor_text or "",
        designer_engine=args.designer or None,
        num_takes=args.takes,
        base_seed=args.seed,
        archetype_id=args.archetype or "",
        cfg_value=args.cfg,
        inference_timesteps=args.steps,
        temperature=args.temperature,
    )
    saved_entry = None
    if args.save_name and res["candidates"]:
        arch = get_voice_archetype(args.archetype) if args.archetype else None
        first = res["candidates"][0]
        store = DesignedVoiceStore.load()
        dv = store.register_from_wav(
            src_wav=Path(first["wav_path"]),
            name=args.save_name,
            designer_engine=res["designer_engine"],
            design_prompt=res["design_prompt"],
            anchor_text=res["anchor_text"],
            archetype_id=args.archetype or "",
            recommended_control=args.control or (arch.recommended_control if arch else ""),
            recommended_fx=args.fx or (arch.recommended_fx if arch else "none"),
            seed=first["seed"],
            voice_id=args.voice_id or None,
        )
        saved_entry = dv.to_dict()
    return _emit({**res, "saved_voice": saved_entry})


def cmd_save_designed_voice(args: argparse.Namespace) -> int:
    src_wav = Path(args.wav)
    if not src_wav.is_file():
        return _emit({"ok": False, "message": f"Candidate WAV not found: {src_wav}"}, exit_code=1)
    arch = get_voice_archetype(args.archetype) if args.archetype else None
    store = DesignedVoiceStore.load()
    dv = store.register_from_wav(
        src_wav=src_wav,
        name=args.name,
        designer_engine=args.designer or "qwen_design",
        design_prompt=args.prompt or (arch.design_prompt if arch else ""),
        anchor_text=args.anchor_text or (arch.anchor_text if arch else ""),
        archetype_id=args.archetype or "",
        recommended_control=args.control or (arch.recommended_control if arch else ""),
        recommended_fx=args.fx or (arch.recommended_fx if arch else "none"),
        seed=args.seed,
        voice_id=args.voice_id or None,
    )
    return _emit({"ok": True, "voice": dv.to_dict(), "library_path": str(store.index_path)})


def cmd_list_designed_voices(_args: argparse.Namespace) -> int:
    store = DesignedVoiceStore.load()
    voices = [v.to_dict() for v in store.list_voices()]
    return _emit({"ok": True, "count": len(voices), "voices": voices, "library_dir": str(store.library_dir)})


def cmd_delete_designed_voice(args: argparse.Namespace) -> int:
    store = DesignedVoiceStore.load()
    removed = store.delete(args.voice_id)
    return _emit({"ok": removed, "voice_id": args.voice_id}, exit_code=0 if removed else 1)


def cmd_export_showcase(args: argparse.Namespace) -> int:
    from comparison_page import export_comparison_html

    notes = {}
    if args.notes_json and Path(args.notes_json).is_file():
        notes = json.loads(Path(args.notes_json).read_text(encoding="utf-8"))
    allowed_keys = _resolve_cli_allowed_keys(args)
    res = export_comparison_html(
        mo2_path=Path(args.mo2),
        output_dir=Path(args.out_dir) if args.out_dir else None,
        plugins=args.plugins,
        voice_types=getattr(args, "voice_types", None),
        allowed_keys=allowed_keys,
        csv_path=args.csv or None,
        title=args.title or "",
        subtitle=args.subtitle or "",
        director_notes=notes,
        limit=args.limit,
    )
    return _emit(res)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Agent & CLI controller for Immersive Chinese Voice")
    sub = p.add_subparsers(dest="subcmd", required=True)

    sub.add_parser("doctor", help="Inspect GPU VRAM, tools, and installed engines")

    s_scan = sub.add_parser("scan", help="Scan MO2 instance for voice, BSA, DBVO, and FX mods")
    s_scan.add_argument("--mo2", required=True)
    s_scan.add_argument("--csv", default="")

    def _add_mod_filters(sp):
        sp.add_argument("--mo2", required=True)
        sp.add_argument("--csv", default="")
        sp.add_argument("--mods", nargs="*", default=[])
        sp.add_argument("--vanilla-bsas", nargs="*", default=[])
        sp.add_argument("--bsa-mods", nargs="*", default=[])
        sp.add_argument("--dbvo-mods", nargs="*", default=[])
        sp.add_argument("--fx-mods", nargs="*", default=[])

    s_spk = sub.add_parser("speakers", help="List VoiceTypes, profiles, and sample clips")
    _add_mod_filters(s_spk)
    s_spk.add_argument("--decode-samples", action="store_true")

    s_aud_c = sub.add_parser("audit-candidates", help="List borderline tone-words/brackets/short barks")
    _add_mod_filters(s_aud_c)
    s_aud_c.add_argument("--decode-ambiguous", action="store_true")
    s_aud_c.add_argument("--limit", type=int, default=60)

    s_lines = sub.add_parser("lines", help="Dump all dialogue lines of selected mods for script/typo review")
    _add_mod_filters(s_lines)
    s_lines.add_argument("--include-filtered", action="store_true")
    s_lines.add_argument("--limit", type=int, default=0)

    s_prof = sub.add_parser("set-profile", help="Configure VoiceProfile for a VoiceType or global default")
    s_prof.add_argument("--mo2", required=True)
    s_prof.add_argument("--default", action="store_true")
    s_prof.add_argument("--plugin", default="")
    s_prof.add_argument("--voice-type", default="")
    s_prof.add_argument("--engine", default=None)
    s_prof.add_argument("--ref-mode", choices=["auto", "voice_bank", "per_line", "designed"], default=None)
    s_prof.add_argument("--designed-voice", default=None, help="Voice ID from DesignedVoiceStore")
    s_prof.add_argument("--custom-ref", default=None, help="Explicit custom reference WAV path")
    s_prof.add_argument("--cloning-mode", choices=["controllable", "ultimate"], default=None)
    s_prof.add_argument("--bank-stems", nargs="*", default=None)
    s_prof.add_argument("--control", default=None)
    s_prof.add_argument("--cfg", type=float, default=None)
    s_prof.add_argument("--steps", type=int, default=None)
    s_prof.add_argument("--emo-alpha", type=float, default=None)
    s_prof.add_argument("--emo-vector", nargs=8, type=float, default=None)
    s_prof.add_argument("--speed-mode", choices=["fixed", "dynamic"], default=None)
    s_prof.add_argument("--speed", type=float, default=None)
    s_prof.add_argument("--fx", default=None)
    for flag in ("adaptive-room", "early-echo", "reuse-duplicates"):
        s_prof.add_argument("--" + flag, action=argparse.BooleanOptionalAction, default=None)
    for flag in ("age-note", "texture"):
        s_prof.add_argument("--" + flag)
    for flag in ("pitch-min", "pitch-max"):
        s_prof.add_argument("--" + flag, type=float)
    s_prof.add_argument("--reverb-mix", type=float, default=None, help="Parallel convolution reverb intensity multiplier (0.0-2.0)")
    s_prof.add_argument("--spatial-match", type=lambda v: v.lower() in ("1", "true", "yes"), default=None)
    s_prof.add_argument("--denoise", type=lambda v: v.lower() in ("1", "true", "yes"), default=None)
    s_prof.add_argument("--cn-anchor", type=lambda v: v.lower() in ("1", "true", "yes"), default=None)
    s_prof.add_argument("--lufs", type=lambda v: v.lower() in ("1", "true", "yes"), default=None)

    s_trial = sub.add_parser("audition", help="Synthesize A/B audition WAVs without touching game output")
    s_trial.add_argument("--mo2", required=True)
    s_trial.add_argument("--plugin", required=True)
    s_trial.add_argument("--voice-type", required=True)
    s_trial.add_argument("--source", required=True)
    s_trial.add_argument("--text", required=True)
    s_trial.add_argument("--engine", default=None)
    s_trial.add_argument("--ref-mode", choices=["auto", "voice_bank", "per_line", "designed"], default=None)
    s_trial.add_argument("--designed-voice", default=None)
    s_trial.add_argument("--custom-ref", default=None)
    s_trial.add_argument("--cloning-mode", choices=["controllable", "ultimate"], default=None)
    s_trial.add_argument("--control", default=None)
    s_trial.add_argument("--cfg", type=float, default=None)
    s_trial.add_argument("--steps", type=int, default=None)
    s_trial.add_argument("--emo-alpha", type=float, default=None)
    s_trial.add_argument("--emo-vector", nargs=8, type=float, default=None)
    s_trial.add_argument("--fx", default=None)
    s_trial.add_argument("--reverb-mix", type=float, default=None)
    s_trial.add_argument("--spatial-match", type=lambda v: v.lower() in ("1", "true", "yes"), default=None)
    s_trial.add_argument("--denoise", action="store_true")
    s_trial.add_argument("--cn-anchor", action="store_true")
    s_trial.add_argument("--lufs", action="store_true")
    s_trial.add_argument("--tag", default="agent_trial")

    s_sel = sub.add_parser("set-selection", help="Mark a voice item as skip, force, or clear")
    s_sel.add_argument("--mo2", required=True)
    s_sel.add_argument("--plugin", default="")
    s_sel.add_argument("--voice-type", default="")
    s_sel.add_argument("--stem", required=True)
    s_sel.add_argument("--action", choices=["skip", "force", "clear"], required=True)

    s_ovr = sub.add_parser("override-text", help="Override Chinese dubbing script and optional prefix splice")
    s_ovr.add_argument("--mo2", required=True)
    s_ovr.add_argument("--plugin", required=True)
    s_ovr.add_argument("--voice-type", required=True)
    s_ovr.add_argument("--stem", required=True)
    s_ovr.add_argument("--text", required=True)
    s_ovr.add_argument("--splice-sec", type=float, default=None)
    s_ovr.add_argument("--splice-tail-sec", type=float, default=None, help="Splice original trailing vocalization from this timestamp (s) to end")
    s_ovr.add_argument("--style", default=None, help="Per-line acting style override (pass '' to force neutral)")
    s_ovr.add_argument("--clear-style", action="store_true", help="Remove per-line style override and inherit speaker profile")

    s_gen = sub.add_parser("generate", help="Run full 4-stage batch generation and FUZ deployment")
    _add_mod_filters(s_gen)
    s_gen.add_argument("--engine", default=None)
    s_gen.add_argument("--gpu-workers", type=int, choices=(0, 1, 2, 3), default=0,
                       help="0 uses live free VRAM. Manual requests are capped by available memory.")
    s_gen.add_argument("--batch-steps", type=int, choices=(0, 4, 6, 8, 10, 12, 14, 16), default=0,
                       help="VoxCPM batch override. 0 keeps each actor's recipe.")

    def _add_output_scope_filters(sp):
        sp.add_argument("--plugins", nargs="*", default=None)
        sp.add_argument("--voice-types", nargs="*", default=None, help="Filter by VoiceType or Plugin/VoiceType")
        sp.add_argument("--mods", nargs="*", default=None, help="Filter to keys owned by these loose MO2 mods")
        sp.add_argument("--bsa-mods", nargs="*", default=None, help="Filter to keys owned by these BSA MO2 mods")

    s_qa = sub.add_parser("qa", help="Inspect generated FUZ output and rank suspicious outliers")
    s_qa.add_argument("--mo2", required=True)
    s_qa.add_argument("--csv", default="")
    s_qa.add_argument("--decode", action="store_true", help="Decode suspect FUZ & original audio to WAV for ear QA")
    s_qa.add_argument("--decode-all", action="store_true")
    s_qa.add_argument("--analyse", action="store_true", help="Analyse all selected clips before ranking")
    s_qa.add_argument("--voiceprint", action="store_true", help="Compare speaker consistency locally with CAMPPlus")
    s_qa.add_argument("--asr", action="store_true", help="Full local Mandarin transcript and timing QA")
    s_qa.add_argument("--asr-device", choices=("auto", "cpu", "cuda"), default="auto")
    s_qa.add_argument("--top", type=int, default=40)
    _add_output_scope_filters(s_qa)

    s_reg = sub.add_parser("regen", help="Regenerate a single voice file + LIP + FUZ")
    s_reg.add_argument("--mo2", required=True)
    s_reg.add_argument("--plugin", required=True)
    s_reg.add_argument("--voice-type", required=True)
    s_reg.add_argument("--stem", required=True)
    s_reg.add_argument("--text", required=True)
    s_reg.add_argument("--source", default="")
    s_reg.add_argument("--engine", default=None)
    s_reg.add_argument("--splice-sec", type=float, default=None)
    s_reg.add_argument("--splice-tail-sec", type=float, default=None, help="Splice original trailing vocalization from this timestamp (s) to end")
    s_reg.add_argument("--style", default=None, help="Per-line acting style override (pass '' to force neutral)")
    s_reg.add_argument("--clear-style", action="store_true", help="Remove per-line style override and inherit speaker profile")

    s_pack = sub.add_parser("pack", help="Export standalone .7z/.zip voice pack archive")
    s_pack.add_argument("--mo2", required=True)
    s_pack.add_argument("--archive-name", default="")
    _add_output_scope_filters(s_pack)

    sub.add_parser("design-presets", help="List built-in Skyrim character Voice Design archetypes")

    s_dv = sub.add_parser("design-voice", help="Design candidate character voices from scratch via Qwen3-TTS VoiceDesign or VoxCPM2")
    s_dv.add_argument("--prompt", default="", help="Natural-language character voice description")
    s_dv.add_argument("--archetype", default="", help="Optional Skyrim archetype preset ID")
    s_dv.add_argument("--anchor-text", default="", help="Calibration dialogue text (10-12s mid-register recommended)")
    s_dv.add_argument("--designer", choices=["qwen_design", "voxcpm", "mock"], default=None)
    s_dv.add_argument("--takes", type=int, default=3)
    s_dv.add_argument("--seed", type=int, default=42)
    s_dv.add_argument("--cfg", type=float, default=2.2)
    s_dv.add_argument("--steps", type=int, default=16)
    s_dv.add_argument("--temperature", type=float, default=0.85)
    s_dv.add_argument("--save-name", default="", help="Optional: immediately register Take #1 under this name")
    s_dv.add_argument("--voice-id", default="")
    s_dv.add_argument("--control", default="")
    s_dv.add_argument("--fx", default="")

    s_sdv = sub.add_parser("save-designed-voice", help="Lock an ear-verified candidate WAV into DesignedVoiceStore")
    s_sdv.add_argument("--wav", required=True)
    s_sdv.add_argument("--name", required=True)
    s_sdv.add_argument("--voice-id", default="")
    s_sdv.add_argument("--designer", default="qwen_design")
    s_sdv.add_argument("--prompt", default="")
    s_sdv.add_argument("--anchor-text", default="")
    s_sdv.add_argument("--archetype", default="")
    s_sdv.add_argument("--control", default="")
    s_sdv.add_argument("--fx", default="none")
    s_sdv.add_argument("--seed", type=int, default=42)

    sub.add_parser("list-designed-voices", help="List saved voices in DesignedVoiceStore")

    s_ddv = sub.add_parser("delete-designed-voice", help="Delete a voice from DesignedVoiceStore")
    s_ddv.add_argument("--voice-id", required=True)

    s_show = sub.add_parser("export-showcase", help="Generate an interactive HTML bilingual & A/B comparison page")
    s_show.add_argument("--mo2", required=True)
    s_show.add_argument("--out-dir", default="")
    s_show.add_argument("--csv", default="")
    s_show.add_argument("--title", default="")
    s_show.add_argument("--subtitle", default="")
    s_show.add_argument("--notes-json", default="")
    s_show.add_argument("--limit", type=int, default=400)
    _add_output_scope_filters(s_show)

    s_rlip = sub.add_parser("repair-lips", help="Losslessly generate and mux missing FaceFX .lip data into existing .fuz files")
    s_rlip.add_argument("--mo2", required=True)
    s_rlip.add_argument("--csv", default="")
    _add_output_scope_filters(s_rlip)

    return p


_HANDLERS = {
    "doctor": cmd_doctor,
    "scan": cmd_scan,
    "speakers": cmd_speakers,
    "audit-candidates": cmd_audit_candidates,
    "lines": cmd_lines,
    "set-profile": cmd_set_profile,
    "audition": cmd_audition,
    "set-selection": cmd_set_selection,
    "override-text": cmd_override_text,
    "generate": cmd_generate,
    "qa": cmd_qa,
    "regen": cmd_regen,
    "pack": cmd_pack,
    "design-presets": cmd_design_presets,
    "design-voice": cmd_design_voice,
    "save-designed-voice": cmd_save_designed_voice,
    "list-designed-voices": cmd_list_designed_voices,
    "delete-designed-voice": cmd_delete_designed_voice,
    "export-showcase": cmd_export_showcase,
    "repair-lips": cmd_repair_lips,
}


#: Commands that use the GPU or rewrite generated files. They wait their turn with the web page.
_JOBS = {"generate": "批量配音", "regen": "单句重制", "audition": "试音",
         "design-voice": "声线设计", "repair-lips": "口型修复"}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    name = _JOBS.get(args.subcmd)
    if args.subcmd == "qa" and (args.asr or args.voiceprint):
        name = "语音质检"
    if not name:
        return _HANDLERS[args.subcmd](args)
    try:
        with Job(name):
            return _HANDLERS[args.subcmd](args)
    except JobBusy as exc:
        return _emit({"ok": False, "busy": True, "message": str(exc)}, exit_code=1)


if __name__ == "__main__":
    sys.exit(main())
