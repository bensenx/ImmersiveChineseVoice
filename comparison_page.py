"""Interactive HTML Bilingual & Multi-Method Comparison Showcase Builder (`comparison_page.py`).

Generates a standalone, zero-CDN, Hi-Fi Studio Console web preview bundle
(`<showcase_dir>/index.html` + decoded `audio/` WAVs) for any dubbed MO2 mod(s)
or Voice Design vs. Voice Cloning experiment.

Features:
  - Tactile Studio Console Light & Dark themes (matching Mandarin Born v6 aesthetic)
  - Side-by-side Chinese Dub vs. Original English + optional Alternate Take (e.g., Cloned vs. Designed)
  - Instant filters by Plugin, VoiceType, Synthesis Mode (Cloned / Voice-Designed / Spliced / Styled), & Search
  - Sequential Radio Auto-Play, WebAudio +10 dB Quiet-Detail Boost, Keyboard Shortcuts (Space / J / K)
  - 1-Click Line Feedback / Favorite Picker with instant clipboard summary export
"""
from __future__ import annotations

from datetime import datetime
import json
import logging
import re
import shutil
from pathlib import Path
from urllib.parse import quote

from audio_fx import analyze_spatial_acoustics, analyze_wav_acoustics
from mo2_pipeline import (
    OUTPUT_MOD_NAME,
    _lookup_3tuple_or_stem,
    load_source_map,
    load_splice_overrides,
    load_splice_tail_overrides,
    load_style_overrides,
    load_text_overrides,
    matches_voice_entry_filter,
    normalize_voicetype_filters,
    resolve_output_voices_coverage,
    resolve_source_path,
)
from utils import GenerationManifest, PROJECT_ROOT, convert_audio_to_wav, make_voice_key
from voice_design import DesignedVoiceStore
from voice_profiles import VoiceProfileStore

logger = logging.getLogger(__name__)


def _safe_rel_slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_\-.]+", "_", (s or "").strip()).strip("_") or "item"


def export_comparison_html(
    mo2_path: Path | str,
    output_dir: Path | str | None = None,
    *,
    plugins: list[str] | None = None,
    voice_types: list[str] | None = None,
    allowed_keys: set[str] | None = None,
    csv_path: Path | str | None = None,
    title: str = "",
    subtitle: str = "",
    director_notes: dict[str, str] | None = None,
    alternate_takes: dict[str, dict] | None = None,
    extra_showcase_sections: list[dict] | None = None,
    limit: int = 400,
) -> dict:
    """Decode generated `.fuz` + original English audio and emit `<output_dir>/index.html`.

    Args:
        mo2_path: MO2 instance root containing `mods/ChineseVoicePack_Auto`.
        output_dir: Folder where `index.html` and `audio/` WAVs will be written.
        plugins: Optional list of plugin filenames (case-insensitive) to include.
        director_notes: Optional `{canonical_key_or_stem: "note"}` shown on cards.
        alternate_takes: Optional `{canonical_key_or_stem: {"label": "克隆对照", "wav_path": "..."}}`
            for 3-way A/B/Original comparison (e.g., Voice Design vs. Voice Cloning!).
        extra_showcase_sections: Optional custom Voice Design / Unvoiced Studio cards
            (`[{"plugin": ..., "voice_type": ..., "stem": ..., "chinese_text": ..., "cn_wav": ..., ...}]`).
    """
    mo2_root = Path(mo2_path)
    out_mod = mo2_root / "mods" / OUTPUT_MOD_NAME
    voice_root = out_mod / "sound" / "voice"

    if output_dir is None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        bundle_dir = PROJECT_ROOT / "Output_CN" / f"Showcase_{stamp}"
    else:
        bundle_dir = Path(output_dir)
        if bundle_dir.suffix.lower() == ".html":
            html_name = bundle_dir.name
            bundle_dir = bundle_dir.parent
        else:
            html_name = "index.html"
    if "html_name" not in locals():
        html_name = "index.html"

    audio_cn_dir = bundle_dir / "audio" / "cn"
    audio_en_dir = bundle_dir / "audio" / "en"
    audio_alt_dir = bundle_dir / "audio" / "alt"
    audio_cn_dir.mkdir(parents=True, exist_ok=True)
    audio_en_dir.mkdir(parents=True, exist_ok=True)

    plugin_filter = {p.strip().lower() for p in plugins if p and p.strip()} if plugins else None
    vt_bare, vt_scoped = normalize_voicetype_filters(voice_types)
    norm_keys = {k.lower() for k in allowed_keys} if allowed_keys is not None else None
    notes_map = {(k.lower()): v for k, v in (director_notes or {}).items()}
    alt_map = {(k.lower()): v for k, v in (alternate_takes or {}).items()}

    source_map = load_source_map(out_mod) if out_mod.is_dir() else {}
    text_overrides = load_text_overrides(out_mod) if out_mod.is_dir() else {}
    style_overrides = load_style_overrides(out_mod) if out_mod.is_dir() else {}
    splice_overrides = load_splice_overrides(out_mod) if out_mod.is_dir() else {}
    splice_tail_overrides = load_splice_tail_overrides(out_mod) if out_mod.is_dir() else {}
    profile_store = VoiceProfileStore.load(out_mod) if out_mod.is_dir() else VoiceProfileStore(out_mod / "voice_profiles.json")
    design_store = DesignedVoiceStore.load()
    manifest = GenerationManifest(manifest_path=out_mod / "generation_manifest.json")

    fuz_entries: list[tuple[Path, Path, str, str, str, str]] = []
    if voice_root.is_dir():
        for fuz_path in sorted(voice_root.rglob("*.fuz")):
            rel = fuz_path.relative_to(voice_root)
            if len(rel.parts) < 3:
                continue
            plugin, vt, stem = rel.parts[0], rel.parts[1], fuz_path.stem
            key = make_voice_key(plugin, vt, stem)
            if not matches_voice_entry_filter(
                plugin, vt, key,
                plugin_filter=plugin_filter,
                vt_bare_filter=vt_bare,
                vt_scoped_filter=vt_scoped,
                allowed_keys=norm_keys,
            ):
                continue
            fuz_entries.append((fuz_path, rel, plugin, vt, stem, key))
            if limit > 0 and len(fuz_entries) >= limit:
                break

    coverage = None
    if fuz_entries:
        coverage = resolve_output_voices_coverage(
            mo2_root,
            csv_path,
            [Path("sound/voice") / rel for _, rel, _, _, _, _ in fuz_entries],
        )

    items: list[dict] = []
    speakers_meta: dict[str, dict] = {}

    for idx, (fuz_path, _rel, plugin, vt, stem, key) in enumerate(fuz_entries):
        prof = profile_store.resolve(plugin, vt)
        dv = design_store.get(prof.designed_voice_id) if prof.reference_mode == "designed" else None

        override_cn = _lookup_3tuple_or_stem(text_overrides, plugin, vt, stem)
        manifest_cn = manifest.get_text(key)
        cov_cn = coverage.get_chinese(stem, plugin=plugin, voice_type=vt) if coverage else None
        cn_text = override_cn or manifest_cn or cov_cn or ""
        en_text = (coverage.get_english(stem, plugin=plugin, voice_type=vt) if coverage else None) or ""

        file_slug = f"{idx:03d}_{_safe_rel_slug(plugin)}_{_safe_rel_slug(vt)}_{_safe_rel_slug(stem)}"
        cn_wav = audio_cn_dir / f"{file_slug}.wav"
        if not cn_wav.is_file():
            convert_audio_to_wav(fuz_path, cn_wav, temp_dir=audio_cn_dir)
        cn_stats = analyze_wav_acoustics(cn_wav) or {}

        orig_src_str = resolve_source_path(source_map, plugin, vt, stem)
        en_rel_url = ""
        en_stats: dict = {}
        auto_wet = False
        if orig_src_str and Path(orig_src_str).is_file():
            en_wav = audio_en_dir / f"{file_slug}_en.wav"
            if not en_wav.is_file():
                convert_audio_to_wav(Path(orig_src_str), en_wav, temp_dir=audio_en_dir)
            if en_wav.is_file():
                en_rel_url = f"audio/en/{quote(en_wav.name)}"
                en_stats = analyze_wav_acoustics(en_wav) or {}
                if prof.fx_preset in ("", "none") and getattr(prof, "spatial_match", True):
                    auto_wet = bool((analyze_spatial_acoustics(en_wav) or {}).get("is_wet"))

        alt_info = alt_map.get(key.lower()) or alt_map.get(stem.lower())
        if isinstance(alt_info, list):
            alt_info = alt_info[0] if alt_info else None
        alt_rel_url = ""
        alt_label = ""
        alt_stats: dict = {}
        if alt_info and alt_info.get("wav_path") and Path(alt_info["wav_path"]).is_file():
            audio_alt_dir.mkdir(parents=True, exist_ok=True)
            alt_dst = audio_alt_dir / f"{file_slug}_alt.wav"
            if not alt_dst.is_file():
                convert_audio_to_wav(Path(alt_info["wav_path"]), alt_dst, temp_dir=audio_alt_dir)
            if alt_dst.is_file():
                alt_rel_url = f"audio/alt/{quote(alt_dst.name)}"
                alt_label = alt_info.get("label") or "对照方案 B"
                alt_stats = analyze_wav_acoustics(alt_dst) or {}

        line_style = style_overrides.get(key) or ""
        splice_sec = float(splice_overrides.get(key) or 0.0)
        splice_tail_sec = float(splice_tail_overrides.get(key) or 0.0)
        note = notes_map.get(key.lower()) or notes_map.get(stem.lower()) or ""

        eff_fx = prof.fx_preset if prof.fx_preset not in ("", "none") else ("auto_spatial_reverb" if auto_wet else "")
        mode = "designed" if prof.reference_mode == "designed" else "cloned"
        featured = bool(
            mode == "designed"
            or eff_fx
            or splice_sec > 0.05
            or splice_tail_sec > 0.05
            or line_style
            or override_cn is not None
            or alt_rel_url
            or note
        )

        spk_id = f"{plugin.lower()}/{vt.lower()}"
        if spk_id not in speakers_meta:
            speakers_meta[spk_id] = {
                "id": spk_id,
                "plugin": plugin,
                "voice_type": vt,
                "mode": mode,
                "designed_name": dv.name if dv else "",
                "engine": prof.engine or "voxcpm",
                "fx": eff_fx or prof.fx_preset,
                "control": prof.control,
                "count": 0,
            }
        speakers_meta[spk_id]["count"] += 1

        items.append({
            "key": key,
            "plugin": plugin,
            "voice_type": vt,
            "stem": stem,
            "chinese_text": cn_text,
            "english_text": en_text,
            "mode": mode,
            "mode_label": f"原创声线: {dv.name}" if dv else ("原创声线设计" if mode == "designed" else "原声克隆微调"),
            "engine": prof.engine or "voxcpm",
            "fx": eff_fx,
            "splice_sec": round(splice_sec, 2) if splice_sec > 0.05 else 0.0,
            "splice_tail_sec": round(splice_tail_sec, 2) if splice_tail_sec > 0.05 else 0.0,
            "style_override": line_style,
            "polished_script": override_cn is not None,
            "note": note,
            "featured": featured,
            "cn_url": f"audio/cn/{quote(cn_wav.name)}" if cn_wav.is_file() else "",
            "en_url": en_rel_url,
            "alt_url": alt_rel_url,
            "alt_label": alt_label,
            "cn_dur": cn_stats.get("duration"),
            "cn_dbfs": cn_stats.get("dbfs"),
            "en_dur": en_stats.get("duration"),
            "en_dbfs": en_stats.get("dbfs"),
            "alt_dur": alt_stats.get("duration"),
        })

    # Append optional extra showcase cards (e.g., standalone Voice Design / Voice Studio creations)
    for e_idx, ext in enumerate(extra_showcase_sections or []):
        src_cn = Path(ext["cn_wav"])
        if not src_cn.is_file():
            continue
        slug = f"ext_{e_idx:02d}_{_safe_rel_slug(ext.get('stem', 'line'))}"
        dst_cn = audio_cn_dir / f"{slug}.wav"
        if not dst_cn.is_file():
            shutil.copy2(src_cn, dst_cn)
        c_st = analyze_wav_acoustics(dst_cn) or {}

        en_url = ""
        e_st: dict = {}
        if ext.get("en_wav") and Path(ext["en_wav"]).is_file():
            dst_en = audio_en_dir / f"{slug}_en.wav"
            if not dst_en.is_file():
                convert_audio_to_wav(Path(ext["en_wav"]), dst_en, temp_dir=audio_en_dir)
            if dst_en.is_file():
                en_url = f"audio/en/{quote(dst_en.name)}"
                e_st = analyze_wav_acoustics(dst_en) or {}

        alt_url = ""
        if ext.get("alt_wav") and Path(ext["alt_wav"]).is_file():
            audio_alt_dir.mkdir(parents=True, exist_ok=True)
            dst_alt = audio_alt_dir / f"{slug}_alt.wav"
            if not dst_alt.is_file():
                convert_audio_to_wav(Path(ext["alt_wav"]), dst_alt, temp_dir=audio_alt_dir)
            if dst_alt.is_file():
                alt_url = f"audio/alt/{quote(dst_alt.name)}"

        plugin = ext.get("plugin") or "VoiceDesign_Studio.esp"
        vt = ext.get("voice_type") or "DesignedCharacter"
        mode = ext.get("mode") or "designed"
        spk_id = f"{plugin.lower()}/{vt.lower()}"
        if spk_id not in speakers_meta:
            speakers_meta[spk_id] = {
                "id": spk_id,
                "plugin": plugin,
                "voice_type": vt,
                "mode": mode,
                "designed_name": ext.get("designed_name") or vt,
                "engine": ext.get("engine") or "qwen_design + voxcpm",
                "fx": ext.get("fx") or "none",
                "control": ext.get("control") or "",
                "count": 0,
            }
        speakers_meta[spk_id]["count"] += 1

        items.append({
            "key": make_voice_key(plugin, vt, ext.get("stem") or slug),
            "plugin": plugin,
            "voice_type": vt,
            "stem": ext.get("stem") or slug,
            "chinese_text": ext.get("chinese_text") or "",
            "english_text": ext.get("english_text") or "",
            "mode": mode,
            "mode_label": ext.get("mode_label") or "原创声线设计",
            "engine": ext.get("engine") or "qwen_design → voxcpm",
            "fx": ext.get("fx") or "",
            "splice_sec": float(ext.get("splice_sec") or 0.0),
            "style_override": ext.get("style_override") or "",
            "polished_script": bool(ext.get("polished_script", True)),
            "note": ext.get("note") or "",
            "featured": True,
            "cn_url": f"audio/cn/{quote(dst_cn.name)}",
            "en_url": en_url,
            "alt_url": alt_url,
            "alt_label": ext.get("alt_label") or "对照方案 B",
            "cn_dur": c_st.get("duration"),
            "cn_dbfs": c_st.get("dbfs"),
            "en_dur": e_st.get("duration"),
            "en_dbfs": e_st.get("dbfs"),
            "alt_dur": None,
        })

    page_title = title.strip() or "Mandarin Born — 天际模组中文化配音对比试听台"
    page_sub = subtitle.strip() or (
        f"MO2 实例：{mo2_root} · 共收录 {len(items)} 条语音 / {len(speakers_meta)} 位角色声线（100% 本地离线合成 + Runalip 口型同步）"
    )

    payload = {
        "title": page_title,
        "subtitle": page_sub,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "speakers": list(speakers_meta.values()),
        "items": items,
    }

    html_out = bundle_dir / html_name
    html_out.write_text(_render_showcase_html(payload), encoding="utf-8")
    return {
        "ok": True,
        "html_path": str(html_out.resolve()),
        "bundle_dir": str(bundle_dir.resolve()),
        "item_count": len(items),
        "speaker_count": len(speakers_meta),
    }


def _render_showcase_html(payload: dict) -> str:
    data_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    title_esc = (
        payload["title"]
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    return f"""<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title_esc}</title>
<style>
  :root {{
    --bg: #e9eff5;
    --bg-grad: radial-gradient(circle at 10% 0%, #f5f8fc 0%, #e9eff5 55%, #e1e8f0 100%);
    --surface: #f2f6fb;
    --card: #f7f9fd;
    --subtle: #e3eaf2;
    --text: #151f30;
    --text-2: #475569;
    --text-3: #64748b;
    --border: rgba(100, 116, 139, 0.18);
    --border-strong: rgba(100, 116, 139, 0.30);
    --accent: #4f46e5;
    --accent-soft: rgba(79, 70, 229, 0.11);
    --accent-border: rgba(79, 70, 229, 0.35);
    --emerald: #059669;
    --emerald-soft: rgba(5, 150, 105, 0.11);
    --amber: #d97706;
    --amber-soft: rgba(217, 119, 6, 0.12);
    --violet: #7c3aed;
    --violet-soft: rgba(124, 58, 237, 0.11);
    --shadow: 0 10px 28px rgba(15, 23, 42, 0.07);
    --font-sans: "Segoe UI Variable", "Segoe UI", "PingFang SC", "Microsoft YaHei UI", system-ui, sans-serif;
    --font-mono: "Cascadia Code", "JetBrains Mono", Consolas, monospace;
  }}
  [data-theme="dark"] {{
    --bg: #131720;
    --bg-grad: radial-gradient(circle at 12% 0%, #1c2333 0%, #131720 56%, #0f121a 100%);
    --surface: #191f2c;
    --card: #1e2535;
    --subtle: #151a25;
    --text: #eef3fb;
    --text-2: #a3b1c6;
    --text-3: #6f809a;
    --border: rgba(148, 163, 184, 0.14);
    --border-strong: rgba(148, 163, 184, 0.26);
    --accent: #7871ff;
    --accent-soft: rgba(120, 113, 255, 0.16);
    --accent-border: rgba(120, 113, 255, 0.44);
    --emerald: #34d399;
    --emerald-soft: rgba(52, 211, 153, 0.14);
    --amber: #fbbf24;
    --amber-soft: rgba(251, 191, 36, 0.14);
    --violet: #c084fc;
    --violet-soft: rgba(192, 132, 252, 0.15);
    --shadow: 0 14px 36px rgba(4, 6, 12, 0.50);
  }}
  *, *::before, *::after {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    min-height: 100vh;
    font-family: var(--font-sans);
    color: var(--text);
    background: var(--bg);
    background-image: var(--bg-grad);
    background-attachment: fixed;
    line-height: 1.55;
    padding-bottom: 84px;
    -webkit-font-smoothing: antialiased;
  }}
  .top-shell {{
    position: sticky;
    top: 0;
    z-index: 30;
    background: color-mix(in srgb, var(--surface) 88%, transparent);
    backdrop-filter: blur(14px);
    border-bottom: 1px solid var(--border);
  }}
  .top-inner {{
    max-width: 1280px;
    margin: 0 auto;
    padding: 16px 24px 14px;
  }}
  .brand-row {{
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 16px;
    flex-wrap: wrap;
  }}
  .eyebrow {{
    display: inline-flex;
    align-items: center;
    gap: 7px;
    font-size: 11.5px;
    font-weight: 700;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: var(--accent);
    margin-bottom: 4px;
  }}
  h1 {{
    margin: 0;
    font-size: 21px;
    font-weight: 700;
    letter-spacing: -0.01em;
  }}
  .sub {{
    margin: 3px 0 0;
    font-size: 13px;
    color: var(--text-2);
  }}
  .utility-row {{
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }}
  button, select, input {{
    font-family: inherit;
    color: inherit;
  }}
  .btn {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 7px 13px;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: var(--card);
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.16s ease;
  }}
  .btn:hover {{ border-color: var(--border-strong); }}
  .btn.active, .btn-primary {{
    background: var(--accent);
    border-color: var(--accent);
    color: #fff;
  }}
  .btn-emerald.active {{
    background: var(--emerald);
    border-color: var(--emerald);
    color: #06281e;
  }}
  .toolbar {{
    display: flex;
    align-items: center;
    gap: 9px;
    flex-wrap: wrap;
    margin-top: 13px;
  }}
  .pill-group {{
    display: inline-flex;
    background: var(--subtle);
    padding: 3px;
    border-radius: 11px;
    border: 1px solid var(--border);
    gap: 3px;
  }}
  .pill-tab {{
    border: none;
    background: transparent;
    padding: 5px 12px;
    border-radius: 8px;
    font-size: 12.5px;
    font-weight: 600;
    color: var(--text-2);
    cursor: pointer;
  }}
  .pill-tab.active {{
    background: var(--card);
    color: var(--text);
    box-shadow: 0 2px 6px rgba(0,0,0,0.12);
  }}
  .ctrl-input {{
    padding: 6.5px 11px;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: var(--subtle);
    font-size: 13px;
    outline: none;
  }}
  .ctrl-input:focus {{ border-color: var(--accent); }}
  .search-input {{ min-width: 220px; flex: 1; max-width: 340px; }}
  .count-readout {{
    margin-left: auto;
    font-size: 12.5px;
    font-family: var(--font-mono);
    color: var(--text-3);
  }}
  main {{
    max-width: 1280px;
    margin: 20px auto 0;
    padding: 0 24px;
  }}
  .speaker-strip {{
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(275px, 1fr));
    gap: 11px;
    margin-bottom: 20px;
  }}
  .spk-card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 12px 15px;
    cursor: pointer;
    transition: border-color 0.16s, transform 0.16s;
  }}
  .spk-card:hover {{ border-color: var(--accent-border); transform: translateY(-1px); }}
  .spk-card.selected {{ border-color: var(--accent); background: var(--accent-soft); }}
  .spk-top {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; }}
  .spk-vt {{ font-weight: 700; font-size: 14px; }}
  .spk-meta {{ font-size: 12px; color: var(--text-2); margin-top: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .tag {{
    display: inline-flex;
    align-items: center;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.01em;
  }}
  .tag-clone {{ background: var(--accent-soft); color: var(--accent); }}
  .tag-design {{ background: var(--violet-soft); color: var(--violet); }}
  .tag-emerald {{ background: var(--emerald-soft); color: var(--emerald); }}
  .tag-amber {{ background: var(--amber-soft); color: var(--amber); }}
  .line-list {{
    display: flex;
    flex-direction: column;
    gap: 11px;
  }}
  .line-card {{
    display: grid;
    grid-template-columns: 1fr 390px;
    gap: 18px;
    align-items: center;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 15px 18px;
    box-shadow: var(--shadow);
    transition: border-color 0.16s;
  }}
  .line-card.playing {{
    border-color: var(--accent);
    box-shadow: 0 0 0 2px var(--accent-soft), var(--shadow);
  }}
  .line-card.flagged {{
    border-color: var(--amber);
  }}
  .card-head {{
    display: flex;
    align-items: center;
    gap: 7px;
    flex-wrap: wrap;
    margin-bottom: 6px;
  }}
  .stem-id {{
    font-family: var(--font-mono);
    font-size: 11.5px;
    color: var(--text-3);
  }}
  .cn-line {{
    font-size: 15.5px;
    font-weight: 600;
    line-height: 1.5;
    margin: 2px 0;
  }}
  .en-line {{
    font-size: 12.8px;
    color: var(--text-2);
    margin-top: 3px;
  }}
  .director-note {{
    margin-top: 6px;
    font-size: 12px;
    color: var(--emerald);
    display: flex;
    align-items: center;
    gap: 6px;
  }}
  .players-col {{
    display: flex;
    flex-direction: column;
    gap: 8px;
  }}
  .track-row {{
    display: grid;
    grid-template-columns: 118px 1fr 72px;
    align-items: center;
    gap: 9px;
    background: var(--subtle);
    border: 1px solid var(--border);
    border-radius: 11px;
    padding: 5px 10px;
  }}
  .track-label {{
    font-size: 11.5px;
    font-weight: 700;
    color: var(--text-2);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .track-label.cn {{ color: var(--emerald); }}
  .track-label.alt {{ color: var(--violet); }}
  .track-metrics {{
    font-family: var(--font-mono);
    font-size: 11px;
    color: var(--text-3);
    text-align: right;
  }}
  audio {{
    width: 100%;
    height: 29px;
  }}
  .card-foot-actions {{
    display: flex;
    justify-content: flex-end;
    gap: 8px;
    margin-top: 2px;
  }}
  .flag-btn {{
    border: 1px solid var(--border);
    background: transparent;
    border-radius: 8px;
    padding: 3px 9px;
    font-size: 11.5px;
    color: var(--text-2);
    cursor: pointer;
  }}
  .flag-btn.active {{
    background: var(--amber-soft);
    border-color: var(--amber);
    color: var(--amber);
    font-weight: 700;
  }}
  .dock {{
    position: fixed;
    left: 0;
    right: 0;
    bottom: 0;
    z-index: 40;
    background: color-mix(in srgb, var(--surface) 92%, transparent);
    backdrop-filter: blur(14px);
    border-top: 1px solid var(--border);
    padding: 11px 24px;
  }}
  .dock-inner {{
    max-width: 1280px;
    margin: 0 auto;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    font-size: 13px;
  }}
  .kbd {{
    display: inline-block;
    padding: 1px 6px;
    border-radius: 5px;
    border: 1px solid var(--border-strong);
    font-family: var(--font-mono);
    font-size: 11px;
    color: var(--text-2);
  }}
  @media (max-width: 900px) {{
    .line-card {{ grid-template-columns: 1fr; }}
  }}
</style>
</head>
<body>
  <header class="top-shell">
    <div class="top-inner">
      <div class="brand-row">
        <div>
          <div class="eyebrow">Mandarin Born · Studio Audition Console</div>
          <h1 id="page-title"></h1>
          <p class="sub" id="page-sub"></p>
        </div>
        <div class="utility-row">
          <button type="button" class="btn btn-primary" id="btn-ab-cinema" title="先播英文原声、再播中文配音并自动滚屏，适合 OBS 录屏制作 B站/抖音 对比视频">🎬 视频录制连播 (原声→中配)</button>
          <button type="button" class="btn btn-emerald" id="btn-autoplay">▶ 连续试听中文配音</button>
          <button type="button" class="btn" id="btn-boost" title="通过 WebAudio 实时放大轻柔台词/气声细节 (+8 dB)">🔊 轻音细节放大: 关</button>
          <button type="button" class="btn" id="btn-theme" title="切换浅色 / 深色控制台">☀ 主题</button>
        </div>
      </div>

      <div class="toolbar">
        <div class="pill-group" id="mode-tabs">
          <button type="button" class="pill-tab active" data-mode="all">全部台词</button>
          <button type="button" class="pill-tab" data-mode="featured">★ 导演精修 / 亮点对比</button>
          <button type="button" class="pill-tab" data-mode="designed">🎨 原创声线设计</button>
          <button type="button" class="pill-tab" data-mode="cloned">🎙 原声克隆</button>
          <button type="button" class="pill-tab" data-mode="flagged">📌 待复核标记</button>
        </div>
        <select id="plugin-filter" class="ctrl-input"><option value="">全部插件 (Plugins)</option></select>
        <select id="speaker-filter" class="ctrl-input"><option value="">全部角色音色 (Speakers)</option></select>
        <input id="search-input" class="ctrl-input search-input" type="search" placeholder="搜索台词、英文原文、角色或文件名…">
        <span class="count-readout" id="count-readout"></span>
      </div>
    </div>
  </header>

  <main>
    <section class="speaker-strip" id="speaker-strip"></section>
    <section class="line-list" id="line-list"></section>
  </main>

  <footer class="dock">
    <div class="dock-inner">
      <div style="color:var(--text-2);">
        快捷键：<span class="kbd">Space</span> 播放/暂停当前句中文 · <span class="kbd">J</span> / <span class="kbd">K</span> 上下句切换 · 点击卡片右上「标记复核」可汇出微调清单
      </div>
      <div style="display:flex;align-items:center;gap:10px;">
        <span id="flag-summary" style="color:var(--amber);font-weight:600;">已标记 0 条待微调</span>
        <button type="button" class="btn btn-primary" id="btn-copy-feedback">📋 复制试听反馈清单</button>
      </div>
    </div>
  </footer>

<script>
const PAYLOAD = {data_json};
const state = {{
  mode: "all",
  plugin: "",
  speaker: "",
  query: "",
  autoPlay: false,
  abCinema: false,
  abTimer: null,
  boost: false,
  activeIdx: 0,
  flagged: new Map(),
}};

let audioCtx = null;
let gainNode = null;
const wiredEls = new WeakSet();

function ensureBoostGraph(audioEl) {{
  if (!state.boost) return;
  try {{
    if (!audioCtx) {{
      audioCtx = new (window.AudioContext || window.webkitAudioContext)();
      gainNode = audioCtx.createGain();
      gainNode.gain.value = state.boost ? 2.5 : 1.0;
      gainNode.connect(audioCtx.destination);
    }}
    if (audioCtx.state === "suspended") audioCtx.resume();
    if (!wiredEls.has(audioEl)) {{
      const src = audioCtx.createMediaElementSource(audioEl);
      src.connect(gainNode);
      wiredEls.add(audioEl);
    }}
  }} catch (e) {{}}
}}

function esc(s) {{
  return String(s ?? "")
    .replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}}

function initHeader() {{
  document.getElementById("page-title").textContent = PAYLOAD.title;
  document.getElementById("page-sub").textContent = PAYLOAD.subtitle;

  const plugins = [...new Set(PAYLOAD.items.map(i => i.plugin))].sort();
  const pSel = document.getElementById("plugin-filter");
  plugins.forEach(p => {{
    const opt = document.createElement("option");
    opt.value = p; opt.textContent = p;
    pSel.appendChild(opt);
  }});

  const sSel = document.getElementById("speaker-filter");
  PAYLOAD.speakers.forEach(s => {{
    const opt = document.createElement("option");
    opt.value = s.id;
    opt.textContent = `${{s.voice_type}} (${{s.count}}) — ${{s.mode === "designed" ? "原创设计" : "原声克隆"}}`;
    sSel.appendChild(opt);
  }});
}}

function renderSpeakers() {{
  const box = document.getElementById("speaker-strip");
  box.innerHTML = PAYLOAD.speakers.map(s => {{
    const active = state.speaker === s.id ? "selected" : "";
    const badge = s.mode === "designed"
      ? `<span class="tag tag-design">🎨 ${{esc(s.designed_name || "原创设计")}}</span>`
      : `<span class="tag tag-clone">🎙 原声克隆</span>`;
    const fxBadge = (s.fx && s.fx !== "none") ? ` · 滤镜:${{esc(s.fx)}}` : "";
    const ctrl = s.control ? s.control : "自然中性声线 + LUFS 响度对齐";
    return `<div class="spk-card ${{active}}" data-spk="${{esc(s.id)}}">
      <div class="spk-top">
        <span class="spk-vt">${{esc(s.voice_type)}}</span>
        ${{badge}}
      </div>
      <div class="spk-meta">${{esc(s.plugin)}} · ${{s.count}} 条${{fxBadge}}</div>
      <div class="spk-meta" title="${{esc(ctrl)}}">${{esc(ctrl)}}</div>
    </div>`;
  }}).join("");

  box.querySelectorAll(".spk-card").forEach(el => {{
    el.addEventListener("click", () => {{
      const id = el.dataset.spk;
      state.speaker = (state.speaker === id) ? "" : id;
      document.getElementById("speaker-filter").value = state.speaker;
      renderSpeakers();
      renderList();
    }});
  }});
}}

function filteredItems() {{
  const q = state.query.toLowerCase().trim();
  return PAYLOAD.items.filter(it => {{
    if (state.mode === "featured" && !it.featured) return false;
    if (state.mode === "designed" && it.mode !== "designed") return false;
    if (state.mode === "cloned" && it.mode !== "cloned") return false;
    if (state.mode === "flagged" && !state.flagged.has(it.key)) return false;
    if (state.plugin && it.plugin !== state.plugin) return false;
    if (state.speaker && `${{it.plugin.toLowerCase()}}/${{it.voice_type.toLowerCase()}}` !== state.speaker) return false;
    if (!q) return true;
    return (
      (it.chinese_text || "").toLowerCase().includes(q) ||
      (it.english_text || "").toLowerCase().includes(q) ||
      it.voice_type.toLowerCase().includes(q) ||
      it.stem.toLowerCase().includes(q) ||
      (it.note || "").toLowerCase().includes(q)
    );
  }});
}}

function stopOtherAudios(current) {{
  document.querySelectorAll("audio").forEach(a => {{
    if (a !== current) {{ a.pause(); a.currentTime = 0; }}
  }});
  document.querySelectorAll(".line-card").forEach(c => c.classList.remove("playing"));
  const card = current ? current.closest(".line-card") : null;
  if (card) card.classList.add("playing");
}}

function renderList() {{
  const list = filteredItems();
  document.getElementById("count-readout").textContent = `${{list.length}} / ${{PAYLOAD.items.length}} 条`;
  const box = document.getElementById("line-list");

  box.innerHTML = list.map((it, idx) => {{
    const isFlag = state.flagged.has(it.key);
    const modeTag = it.mode === "designed"
      ? `<span class="tag tag-design">🎨 ${{esc(it.mode_label)}}</span>`
      : `<span class="tag tag-clone">🎙 ${{esc(it.mode_label)}}</span>`;
    const spliceTag = (it.splice_sec > 0 || it.splice_tail_sec > 0)
      ? `<span class="tag tag-emerald">✂ 原声气口拼接 ${{it.splice_sec > 0 ? ("头" + it.splice_sec + "s") : ""}}${{(it.splice_sec > 0 && it.splice_tail_sec > 0) ? "+" : ""}}${{it.splice_tail_sec > 0 ? ("尾@" + it.splice_tail_sec + "s") : ""}}</span>`
      : "";
    const styleTag = it.style_override ? `<span class="tag tag-amber" title="${{esc(it.style_override)}}">🎭 场景情绪导戏</span>` : "";
    const fxTag = it.fx ? `<span class="tag tag-clone">🔊 ${{esc(it.fx)}}</span>` : "";

    const cnMetrics = [
      it.cn_dur != null ? `${{Number(it.cn_dur).toFixed(1)}}s` : "",
      it.cn_dbfs != null ? `${{Number(it.cn_dbfs).toFixed(1)}}dB` : ""
    ].filter(Boolean).join(" · ");

    const enMetrics = [
      it.en_dur != null ? `${{Number(it.en_dur).toFixed(1)}}s` : "",
      it.en_dbfs != null ? `${{Number(it.en_dbfs).toFixed(1)}}dB` : ""
    ].filter(Boolean).join(" · ");

    const noteHtml = (it.note || it.style_override)
      ? `<div class="director-note">✦ ${{esc(it.note || ("情绪导戏：" + it.style_override))}}</div>`
      : "";

    const enRow = it.en_url ? `
      <div class="track-row">
        <span class="track-label">英文原声</span>
        <audio controls preload="none" src="${{it.en_url}}" data-role="en" data-idx="${{idx}}"></audio>
        <span class="track-metrics">${{esc(enMetrics)}}</span>
      </div>` : "";

    const altRow = it.alt_url ? `
      <div class="track-row">
        <span class="track-label alt" title="${{esc(it.alt_label || "方案 B")}}">${{esc(it.alt_label || "方案 B")}}</span>
        <audio controls preload="none" src="${{it.alt_url}}" data-role="alt"></audio>
        <span class="track-metrics">${{it.alt_dur != null ? Number(it.alt_dur).toFixed(1) + "s" : "对照"}}</span>
      </div>` : "";

    return `<article class="line-card ${{isFlag ? "flagged" : ""}}" data-idx="${{idx}}" data-key="${{esc(it.key)}}">
      <div>
        <div class="card-head">
          <strong>${{esc(it.voice_type)}}</strong>
          ${{modeTag}}${{spliceTag}}${{styleTag}}${{fxTag}}
          <span class="stem-id">${{esc(it.plugin)}} / ${{esc(it.stem)}}</span>
        </div>
        <div class="cn-line">${{esc(it.chinese_text || "（无文本）")}}</div>
        ${{it.english_text ? `<div class="en-line">${{esc(it.english_text)}}</div>` : ""}}
        ${{noteHtml}}
      </div>
      <div class="players-col">
        <div class="track-row">
          <span class="track-label cn">★ 中文终版</span>
          <audio controls preload="none" src="${{it.cn_url}}" data-role="cn" data-idx="${{idx}}"></audio>
          <span class="track-metrics">${{esc(cnMetrics)}}</span>
        </div>
        ${{altRow}}
        ${{enRow}}
        <div class="card-foot-actions">
          <button type="button" class="flag-btn ${{isFlag ? "active" : ""}}" data-flag-key="${{esc(it.key)}}">
            ${{isFlag ? ("📌 已标记: " + esc(state.flagged.get(it.key) || "待微调")) : "📌 标记微调建议"}}
          </button>
        </div>
      </div>
    </article>`;
  }}).join("");

  box.querySelectorAll("audio").forEach(a => {{
    a.addEventListener("play", () => {{
      ensureBoostGraph(a);
      stopOtherAudios(a);
      if (a.dataset.idx !== undefined) state.activeIdx = Number(a.dataset.idx);
    }});
    if (a.dataset.role === "en") {{
      a.addEventListener("ended", () => {{
        if (!state.abCinema) return;
        const curIdx = Number(a.dataset.idx);
        const cnAudio = box.querySelector(`audio[data-role="cn"][data-idx="${{curIdx}}"]`);
        if (cnAudio) {{
          clearTimeout(state.abTimer);
          state.abTimer = setTimeout(() => {{
            if (state.abCinema) cnAudio.play().catch(() => {{}});
          }}, 380);
        }} else {{
          playAbCard(curIdx + 1);
        }}
      }});
    }}
    if (a.dataset.role === "cn") {{
      a.addEventListener("ended", () => {{
        if (state.abCinema) {{
          const nextIdx = Number(a.dataset.idx) + 1;
          clearTimeout(state.abTimer);
          state.abTimer = setTimeout(() => {{
            if (state.abCinema) playAbCard(nextIdx);
          }}, 550);
          return;
        }}
        if (!state.autoPlay) return;
        const nextIdx = Number(a.dataset.idx) + 1;
        const nextAudio = box.querySelector(`audio[data-role="cn"][data-idx="${{nextIdx}}"]`);
        if (nextAudio) {{
          nextAudio.scrollIntoView({{ behavior: "smooth", block: "center" }});
          nextAudio.play().catch(() => {{}});
        }} else {{
          setAutoPlay(false);
        }}
      }});
    }}
  }});

  box.querySelectorAll("[data-flag-key]").forEach(btn => {{
    btn.addEventListener("click", () => {{
      const k = btn.dataset.flagKey;
      if (state.flagged.has(k)) {{
        state.flagged.delete(k);
      }} else {{
        const note = prompt("输入此句的微调想法（可直接回车仅作标记）：", "希望调整语气/重制");
        if (note === null) return;
        state.flagged.set(k, note.trim() || "待微调");
      }}
      updateFlagSummary();
      renderList();
    }});
  }});
}}

function updateFlagSummary() {{
  document.getElementById("flag-summary").textContent = `已标记 ${{state.flagged.size}} 条待微调`;
}}

function playAbCard(idx) {{
  const box = document.getElementById("line-list");
  const card = box.querySelector(`.line-card[data-idx="${{idx}}"]`);
  if (!card) {{
    setAbCinema(false);
    return;
  }}
  state.activeIdx = idx;
  card.scrollIntoView({{ behavior: "smooth", block: "center" }});
  const enAudio = card.querySelector(`audio[data-role="en"]`);
  const cnAudio = card.querySelector(`audio[data-role="cn"]`);
  const target = enAudio || cnAudio;
  if (target) target.play().catch(() => {{}});
  else setAbCinema(false);
}}

function setAbCinema(on) {{
  if (on && state.autoPlay) setAutoPlay(false);
  state.abCinema = on;
  clearTimeout(state.abTimer);
  const btn = document.getElementById("btn-ab-cinema");
  btn.classList.toggle("active", on);
  btn.textContent = on ? "⏹ 停止视频录制连播" : "🎬 视频录制连播 (原声→中配)";
  if (on) {{
    playAbCard(state.activeIdx || 0);
  }} else {{
    document.querySelectorAll("audio").forEach(a => a.pause());
  }}
}}

function setAutoPlay(on) {{
  if (on && state.abCinema) setAbCinema(false);
  state.autoPlay = on;
  const btn = document.getElementById("btn-autoplay");
  btn.classList.toggle("active", on);
  btn.textContent = on ? "⏹ 停止连续试听" : "▶ 连续试听中文配音";
  if (on) {{
    const first = document.querySelector(`#line-list audio[data-role="cn"][data-idx="${{state.activeIdx}}"]`)
      || document.querySelector(`#line-list audio[data-role="cn"]`);
    if (first) first.play().catch(() => {{}});
  }} else {{
    document.querySelectorAll("audio").forEach(a => a.pause());
  }}
}}

document.getElementById("btn-ab-cinema").addEventListener("click", () => setAbCinema(!state.abCinema));
document.getElementById("btn-autoplay").addEventListener("click", () => setAutoPlay(!state.autoPlay));

document.getElementById("btn-boost").addEventListener("click", () => {{
  state.boost = !state.boost;
  const btn = document.getElementById("btn-boost");
  btn.classList.toggle("active", state.boost);
  btn.textContent = state.boost ? "🔊 轻音细节放大: 开 (+8dB)" : "🔊 轻音细节放大: 关";
  if (gainNode) gainNode.gain.value = state.boost ? 2.5 : 1.0;
}});

document.getElementById("btn-theme").addEventListener("click", () => {{
  const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", cur);
  document.getElementById("btn-theme").textContent = cur === "dark" ? "☀ 浅色" : "☾ 深色";
}});

document.querySelectorAll("#mode-tabs .pill-tab").forEach(tab => {{
  tab.addEventListener("click", () => {{
    document.querySelectorAll("#mode-tabs .pill-tab").forEach(t => t.classList.toggle("active", t === tab));
    state.mode = tab.dataset.mode;
    state.activeIdx = 0;
    renderList();
  }});
}});

document.getElementById("plugin-filter").addEventListener("change", (e) => {{
  state.plugin = e.target.value;
  state.activeIdx = 0;
  renderList();
}});

document.getElementById("speaker-filter").addEventListener("change", (e) => {{
  state.speaker = e.target.value;
  state.activeIdx = 0;
  renderSpeakers();
  renderList();
}});

document.getElementById("search-input").addEventListener("input", (e) => {{
  state.query = e.target.value;
  state.activeIdx = 0;
  renderList();
}});

document.getElementById("btn-copy-feedback").addEventListener("click", async () => {{
  if (!state.flagged.size) {{
    alert("当前未标记需要微调的条目；若全部满意可直接启用体验，或点击任意卡片右下角「标记微调建议」。");
    return;
  }}
  const lines = [];
  for (const [k, note] of state.flagged.entries()) {{
    const it = PAYLOAD.items.find(x => x.key === k);
    lines.push(`${{k}} | ${{it ? it.chinese_text : ""}} | 反馈: ${{note}}`);
  }}
  const out = lines.join("\\n");
  try {{
    await navigator.clipboard.writeText(out);
    const btn = document.getElementById("btn-copy-feedback");
    const old = btn.textContent;
    btn.textContent = "✅ 已复制反馈清单！";
    setTimeout(() => {{ btn.textContent = old; }}, 2200);
  }} catch {{
    prompt("请复制以下反馈清单：", out);
  }}
}});

document.addEventListener("keydown", (e) => {{
  if (["INPUT", "TEXTAREA", "SELECT"].includes((e.target.tagName || "").toUpperCase())) return;
  if (e.code === "Space") {{
    e.preventDefault();
    const cur = document.querySelector(`#line-list audio[data-role="cn"][data-idx="${{state.activeIdx}}"]`);
    if (cur) {{
      if (cur.paused) cur.play().catch(() => {{}});
      else cur.pause();
    }}
  }} else if (e.key === "j" || e.key === "J") {{
    const next = document.querySelector(`#line-list audio[data-role="cn"][data-idx="${{state.activeIdx + 1}}"]`);
    if (next) {{
      state.activeIdx += 1;
      next.scrollIntoView({{ behavior: "smooth", block: "center" }});
      next.play().catch(() => {{}});
    }}
  }} else if (e.key === "k" || e.key === "K") {{
    const prev = document.querySelector(`#line-list audio[data-role="cn"][data-idx="${{Math.max(0, state.activeIdx - 1)}}"]`);
    if (prev) {{
      state.activeIdx = Math.max(0, state.activeIdx - 1);
      prev.scrollIntoView({{ behavior: "smooth", block: "center" }});
      prev.play().catch(() => {{}});
    }}
  }}
}});

initHeader();
renderSpeakers();
renderList();
</script>
</body>
</html>
"""
