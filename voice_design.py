"""Voice Design Studio (`voice_design.py`) — Create Skyrim Character Voices From Scratch.

Implements the empirically verified **"Design-Then-Lock"** studio workflow:
  1. **Design / Cast**: Sculpt brand-new character voices from natural-language persona
     prompts using local `Qwen3-TTS-12Hz-1.7B-VoiceDesign` (`qwen_design`) or `VoxCPM2`
     48kHz zero-reference design (`voxcpm`), generating multiple seeded candidate takes.
  2. **Audition & Lock**: Ear-verify candidates (via Web UI or Antigravity Gemini
     `read_file`) and lock the winning voice into `DesignedVoiceStore`
     (`VoicePackStorage/designed_voices/`) with studio `-17.5 dBFS` normalization and
     gentle breath-preserving edge fades.
  3. **Dub Consistently Across Entire Mods**: Bind any `designed_voice_id` either to:
     - **Voice Studio** (`voice_studio.py`) for unrecorded quest/follower mods, OR
     - **Voice Lab** (`VoiceProfile.reference_mode = "designed"`) to re-cast existing
       voiced mods (e.g., replacing amateur mic recordings, robotic xVASynth/ElevenLabs
       placeholder audio, or generic vanilla VoiceTypes) while keeping 48kHz `VoxCPM2`
       controllable scene acting, Runalip lip-sync, and Skyrim vocal FX!
"""
from __future__ import annotations

import array
from dataclasses import asdict, dataclass
from datetime import datetime
import json
import logging
import math
import os
import re
import shutil
import wave
from pathlib import Path

from audio_fx import analyze_wav_acoustics
from utils import PROJECT_ROOT, StateFileError, check_path_part, convert_audio_to_wav

logger = logging.getLogger(__name__)

DEFAULT_DESIGN_LIBRARY_DIR = PROJECT_ROOT / "VoicePackStorage" / "designed_voices"
DEFAULT_DESIGN_TAKES_DIR = PROJECT_ROOT / "Temp" / "voice_design_takes"
DESIGN_LIBRARY_INDEX = "library.json"

# Empirically calibrated mid-register default anchor sentence (10-12s, balanced phonemes,
# NO leading exclamation shouts so locked seeds never inflate pitch in downstream cloning).
DEFAULT_ANCHOR_TEXT_ZH = (
    "旅途漫长，天际的风雪总在不经意间降临。先在火炉旁暖一暖手，再告诉我你的来意吧。"
)


@dataclass(frozen=True)
class VoiceDesignArchetype:
    id: str
    name_zh: str
    name_en: str
    category: str
    design_prompt: str
    anchor_text: str
    recommended_control: str
    recommended_fx: str = "none"

    def to_dict(self) -> dict:
        return asdict(self)


SKYRIM_VOICE_ARCHETYPES: tuple[VoiceDesignArchetype, ...] = (
    VoiceDesignArchetype(
        id="high_elf_archmage",
        name_zh="清冷孤高精灵女法师",
        name_en="High Elf Archmage",
        category="mage",
        design_prompt="二十六岁左右的年轻女性声音，音色清冷空灵且带有一丝知性微哑磁性，吐字优雅从容，语气带着高傲疏离与神秘威严感，音量适中自然。",
        anchor_text="星辰与奥术的轨迹早已注定。凡人，踏入冬堡学院之前，可曾想清追寻禁忌知识的代价？",
        recommended_control="清冷知性、优雅从容且略带高傲疏离感的年轻女法师语气，音量适中自然不喊叫",
        recommended_fx="none",
    ),
    VoiceDesignArchetype(
        id="nord_elder_jarl",
        name_zh="沧桑威严诺德老领主",
        name_en="Weathered Nord Jarl",
        category="warrior",
        design_prompt="六十岁左右的年长男性声音，嗓音低沉浑厚、带有饱经风霜的沙哑质感与深厚胸腔共鸣，语速沉稳缓慢，充满威严与岁月厚重感。",
        anchor_text="天际的暴风雪从不怜悯弱者。握紧你手中的战斧，守住咱们身后的城墙与家园。",
        recommended_control="低沉浑厚、饱经风霜且威严沉稳的年长老战士语气，语速从容不急躁",
        recommended_fx="none",
    ),
    VoiceDesignArchetype(
        id="playful_bosmer_ranger",
        name_zh="灵动俏皮青年女游侠",
        name_en="Playful Bosmer Ranger",
        category="companion",
        design_prompt="二十一岁左右的年轻女性声音，音色清亮甜美、自然鲜活，尾音带着淡淡的狡黠笑意与灵动朝气，保持真实成年女性质感不稚嫩，音量适中自然。",
        anchor_text="森林里的风告诉我前面藏着不少好东西，可别掉队啦，跟紧我的脚步一起去瞧瞧吧。",
        recommended_control="轻巧灵动、带着狡黠笑意与自然俏皮感的年轻女性语气，音量适中自然不喊叫",
        recommended_fx="none",
    ),
    VoiceDesignArchetype(
        id="khajiit_caravan_merchant",
        name_zh="狡黠慵懒虎人行商",
        name_en="Sly Khajiit Merchant",
        category="rogue",
        design_prompt="三十五岁左右的男性声音，音色温润略带慵懒松弛的磁性与狡黠笑意，语调悠闲圆滑、抑扬顿挫，像见多识广的异域行商，音量平和自然。",
        anchor_text="愿你的道路通向温暖的沙地。只要你有亮闪闪的金币，我这里就有全天际最稀罕的宝贝。",
        recommended_control="温润慵懒、带着圆滑笑意与异域松弛感的成年男商贩语气，音量平和自然",
        recommended_fx="none",
    ),
    VoiceDesignArchetype(
        id="stoic_knight_companion",
        name_zh="低沉磁性冷峻男剑士",
        name_en="Stoic Male Companion",
        category="companion",
        design_prompt="二十八岁左右的青年男性声音，音色低沉磁性、略带轻微沙哑颗粒感，语气克制沉稳又暗藏冷幽默与可靠感，吐字干净自然。",
        anchor_text="把剑收好吧，前面那群强盗已经闻风逃走了。今晚我来守夜，你尽管安心休息。",
        recommended_control="低沉磁性、略带沙哑与无奈冷幽默感的沉稳青年男低音，语气内敛自然",
        recommended_fx="none",
    ),
    VoiceDesignArchetype(
        id="gentle_healer_priestess",
        name_zh="温柔圣洁神殿女祭司",
        name_en="Gentle Temple Priestess",
        category="mage",
        design_prompt="二十五岁左右的成熟女性声音，音色温暖柔美、清澈宁静，语速舒缓柔和，充满慈悲关怀与治愈安抚力，音量轻柔适中。",
        anchor_text="愿玛拉的慈光抚平你旅途的伤痛。坐下来歇息片刻吧，这里没有战火与纷争。",
        recommended_control="温柔知性、语调舒缓亲切且充满治愈安抚感的成熟女声，音量柔和自然",
        recommended_fx="none",
    ),
    VoiceDesignArchetype(
        id="vampire_noblewoman",
        name_zh="冷艳魅惑夜族女贵族",
        name_en="Vampire Noblewoman",
        category="noble",
        design_prompt="二十九岁左右的成熟女性声音，音色丝滑低柔、富有暗夜丝绒般的磁性与神秘魅力，语调慵懒优雅又暗藏危险气息，音量适中。",
        anchor_text="漫长的永夜总让人感到无聊。难得有你这样有趣的客人造访古堡，不妨多留片刻。",
        recommended_control="丝滑低柔、优雅神秘且略带危险魅惑感的成熟贵族女声，音量适中从容",
        recommended_fx="none",
    ),
    VoiceDesignArchetype(
        id="gruff_orc_blacksmith",
        name_zh="粗犷豪迈重甲老铁匠",
        name_en="Gruff Orc Blacksmith",
        category="warrior",
        design_prompt="四十五岁左右的壮年男性声音，嗓音粗犷厚重、胸腔共鸣强烈且带着铁砧炉火般的硬朗沙哑，说话直爽干脆、充满力量感。",
        anchor_text="好钢只有在烈火与重锤下才能成型。拿稳这把战锤，别在战场上堕了要塞的名头。",
        recommended_control="粗犷厚重、直爽硬朗且充满力量感的壮年男低音，音量扎实不破音",
        recommended_fx="none",
    ),
    VoiceDesignArchetype(
        id="scheming_thalmor_emissary",
        name_zh="傲慢阴鸷高精灵特使",
        name_en="Thalmor Justiciar",
        category="noble",
        design_prompt="三十八岁左右的成年男性声音，音色清冷锐利、咬字极其讲究精准，语调矜持傲慢、带着居高临下的审视与冷酷压迫感。",
        anchor_text="先祖神洲的耐心是有限度的。收起你那可笑的抵抗，老实回答我的每一个问题。",
        recommended_control="矜持傲慢、咬字冰冷精准且带着居高临下审视感的成年男性语气，音量克制",
        recommended_fx="none",
    ),
    VoiceDesignArchetype(
        id="cheerful_tavern_bard",
        name_zh="明朗洒脱酒馆女诗人",
        name_en="Cheerful Tavern Bard",
        category="companion",
        design_prompt="二十三岁左右的年轻女性声音，音色明朗温润、富有音乐韵律感与亲和力，语气洒脱热情、如春风般令人愉快，音量适中。",
        anchor_text="壁炉烧得正旺，麦酒也刚刚满上。想听一首关于巨龙与英雄的古老歌谣吗，旅人？",
        recommended_control="明朗温润、洒脱亲切且富有叙事感染力的年轻女声，音量适中自然",
        recommended_fx="none",
    ),
    VoiceDesignArchetype(
        id="fierce_shield_maiden",
        name_zh="飒爽坚毅诺德女盾卫",
        name_en="Nord Shield-Maiden",
        category="warrior",
        design_prompt="二十七岁左右的青年女性声音，音色清亮英气、中气十足，吐字干脆果决，充满女武神般的坚毅勇敢与坦荡豪情，音量适中不刺耳。",
        anchor_text="我的剑与盾只为值得信赖的战友而举。只要你敢直面巨龙的怒火，我便与你并肩到底。",
        recommended_control="英气飒爽、果决坚毅且中气十足的青年女战士语气，音量饱满不尖刺",
        recommended_fx="none",
    ),
    VoiceDesignArchetype(
        id="daedric_abyss_overlord",
        name_zh="深渊威压魔神古神音",
        name_en="Daedric Abyss Overlord",
        category="creature",
        design_prompt="古老深邃的低沉男性神祇声音，嗓音极富低频磁性与威严压迫感，语速缓慢悠长，仿佛从湮灭深渊回荡而来，平静却令人敬畏。",
        anchor_text="凡人的野心如同风中残烛，脆弱却又执着。献上你的誓言，我将赐予你超越凡俗的力量。",
        recommended_control="深邃低沉、缓慢悠长且充满古老神祇威压感的低音语气，沉稳克制",
        recommended_fx="daedric_overlord",
    ),
)


def list_voice_archetypes() -> list[dict]:
    return [a.to_dict() for a in SKYRIM_VOICE_ARCHETYPES]


def get_voice_archetype(archetype_id: str) -> VoiceDesignArchetype | None:
    target = (archetype_id or "").strip().lower()
    for a in SKYRIM_VOICE_ARCHETYPES:
        if a.id == target:
            return a
    return None


@dataclass
class DesignedVoice:
    voice_id: str
    name: str
    designer_engine: str
    design_prompt: str
    anchor_text: str
    wav_path: str
    archetype_id: str = ""
    recommended_control: str = ""
    recommended_fx: str = "none"
    seed: int = 42
    duration: float = 0.0
    dbfs: float = -17.5
    sample_rate: int = 24000
    created_at: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "DesignedVoice":
        known = cls.__dataclass_fields__.keys()
        return cls(**{k: v for k, v in data.items() if k in known})


def _slugify_id(name: str) -> str:
    clean = re.sub(r'[<>:"/\\|?*\s]+', "_", (name or "voice").strip()).strip("_.")
    clean = clean[:36] or "voice"
    stamp = datetime.now().strftime("%m%d_%H%M%S")
    return f"vd_{clean}_{stamp}"


def polish_seed_wav(
    src_wav: Path,
    dst_wav: Path,
    *,
    target_dbfs: float = -17.5,
    fade_in_ms: float = 12.0,
    fade_out_ms: float = 24.0,
) -> dict | None:
    """Convert any synthesized seed WAV into a clean mono PCM16 reference file with
    breath-safe gentle fades (`12ms` in, `24ms` out — never hard-gating leading consonants!)
    and studio `-17.5 dBFS` active-speech loudness normalization.
    """
    dst_wav = Path(dst_wav)
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = dst_wav.with_suffix(".seed_tmp.wav")
    if not convert_audio_to_wav(src_wav, tmp_wav, temp_dir=dst_wav.parent):
        return None

    try:
        with wave.open(str(tmp_wav), "rb") as wf:
            rate = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
            ch = wf.getnchannels()
        samples = array.array("h")
        samples.frombytes(raw)
        if ch > 1:
            samples = array.array("h", samples[0::ch])
    except Exception as exc:
        logger.warning("Failed reading seed WAV %s: %s", tmp_wav, exc)
        tmp_wav.unlink(missing_ok=True)
        return None
    finally:
        tmp_wav.unlink(missing_ok=True)

    if not samples or rate <= 0:
        return None

    try:
        import numpy as np
        arr = np.frombuffer(samples, dtype=np.int16).astype(np.float32)

        # Gentle edge fades only (preserve intact leading breath & fricatives!)
        fi = min(int(rate * fade_in_ms / 1000.0), len(arr) // 6)
        fo = min(int(rate * fade_out_ms / 1000.0), len(arr) // 6)
        if fi > 1:
            arr[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)
        if fo > 1:
            arr[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)

        # Normalize active RMS cleanly to target_dbfs (-17.5 dBFS) with -0.6 dBFS peak guard
        win = max(1, int(rate * 0.02))
        n_full = (len(arr) // win) * win
        active_rms = float(np.sqrt(np.mean(arr * arr)))
        if n_full > 0:
            frames = arr[:n_full].reshape(-1, win)
            f_msq = np.mean(frames * frames, axis=1)
            mask = f_msq >= (280.0 * 280.0)
            if np.any(mask):
                active_rms = float(np.sqrt(np.mean(f_msq[mask])))

        if active_rms > 40.0:
            target_rms = 32768.0 * (10.0 ** (target_dbfs / 20.0))
            gain = max(0.25, min(4.0, target_rms / active_rms))
            peak = float(np.max(np.abs(arr)))
            if peak * gain > 30500.0 and peak > 0:
                gain = min(gain, 30500.0 / peak)
            arr = arr * gain

        pcm = np.clip(arr, -32767.0, 32767.0).astype(np.int16)
        out_bytes = pcm.tobytes()
    except Exception:
        out_bytes = samples.tobytes()

    with wave.open(str(dst_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(out_bytes)

    return analyze_wav_acoustics(dst_wav)


class DesignedVoiceStore:
    """Persistent library of studio-designed character voice seeds."""

    def __init__(self, library_dir: Path | None = None):
        self.library_dir = Path(library_dir or DEFAULT_DESIGN_LIBRARY_DIR)
        self.index_path = self.library_dir / DESIGN_LIBRARY_INDEX
        self.voices: dict[str, DesignedVoice] = {}
        #: Entries whose WAV is missing right now, e.g. an unplugged drive. Kept on save.
        self._unavailable: list[dict] = []

    @classmethod
    def load(cls, library_dir: Path | None = None) -> "DesignedVoiceStore":
        store = cls(library_dir)
        if not store.index_path.is_file():
            return store
        try:
            raw = json.loads(store.index_path.read_text(encoding="utf-8"))
            items = raw.get("voices") if isinstance(raw, dict) else raw
            if isinstance(items, list):
                for entry in items:
                    if not isinstance(entry, dict) or not entry.get("voice_id"):
                        continue
                    try:
                        dv = DesignedVoice.from_dict(entry)
                    except TypeError:
                        store._unavailable.append(entry)
                        continue
                    # Resolve relative filename inside library_dir if moved across drives
                    wp = Path(dv.wav_path)
                    if not wp.is_file():
                        local_candidate = store.library_dir / f"{dv.voice_id}.wav"
                        if local_candidate.is_file():
                            dv.wav_path = str(local_candidate)
                    if Path(dv.wav_path).is_file():
                        store.voices[dv.voice_id] = dv
                    else:
                        store._unavailable.append(entry)
        except (ValueError, TypeError) as exc:
            raise StateFileError(f"声线库索引已损坏：{store.index_path}（{exc}）。请修复，或改名备份后重试。") from exc
        return store

    def save(self) -> None:
        self.library_dir.mkdir(parents=True, exist_ok=True)
        ordered = sorted(self.voices.values(), key=lambda v: v.created_at or "", reverse=True)
        kept = [e for e in self._unavailable if e.get("voice_id") not in self.voices]
        from director_audio import save_json
        save_json(self.index_path, {"voices": [v.to_dict() for v in ordered] + kept})

    def list_voices(self) -> list[DesignedVoice]:
        return sorted(self.voices.values(), key=lambda v: v.created_at or "", reverse=True)

    def get(self, voice_id: str) -> DesignedVoice | None:
        if not voice_id:
            return None
        return self.voices.get(voice_id.strip())

    def resolve_wav_path(self, voice_id: str) -> Path | None:
        dv = self.get(voice_id)
        if dv is None:
            return None
        p = Path(dv.wav_path)
        return p if p.is_file() else None

    def register_from_wav(
        self,
        *,
        src_wav: Path,
        name: str,
        designer_engine: str,
        design_prompt: str,
        anchor_text: str,
        archetype_id: str = "",
        recommended_control: str = "",
        recommended_fx: str = "none",
        seed: int = 42,
        voice_id: str | None = None,
    ) -> DesignedVoice:
        self.library_dir.mkdir(parents=True, exist_ok=True)
        vid = check_path_part((voice_id or "").strip(), "声线 ID") or _slugify_id(name or archetype_id or "voice")
        dst_wav = self.library_dir / f"{vid}.wav"
        stats = polish_seed_wav(Path(src_wav), dst_wav)
        if stats is None or not dst_wav.is_file():
            shutil.copy2(src_wav, dst_wav)
            stats = analyze_wav_acoustics(dst_wav) or {}

        dv = DesignedVoice(
            voice_id=vid,
            name=(name or vid).strip(),
            designer_engine=designer_engine,
            design_prompt=design_prompt.strip(),
            anchor_text=anchor_text.strip(),
            wav_path=str(dst_wav.resolve()),
            archetype_id=archetype_id.strip(),
            recommended_control=recommended_control.strip(),
            recommended_fx=(recommended_fx or "none").strip(),
            seed=int(seed),
            duration=float(stats.get("duration") or 0.0),
            dbfs=float(stats.get("dbfs") or -17.5),
            sample_rate=int(stats.get("sample_rate") or 24000),
            created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        self.voices[vid] = dv
        self.save()
        return dv

    def delete(self, voice_id: str) -> bool:
        dv = self.voices.pop((voice_id or "").strip(), None)
        if dv is None:
            return False
        try:
            Path(dv.wav_path).unlink(missing_ok=True)
        except OSError:
            pass
        self.save()
        return True


def resolve_preferred_designer_engine(requested: str | None = None) -> str:
    """Pick `qwen_design` when installed (strongest vocal grain/age sculpting),
    falling back seamlessly to `voxcpm` 48kHz zero-ref voice design."""
    if requested and requested.strip().lower() in ("mock", "qwen_design", "voxcpm", "voxcpm_design"):
        req = requested.strip().lower()
        if req == "voxcpm_design":
            return "voxcpm"
        if req == "mock":
            return "mock"
        # Verify availability if qwen_design requested
        if req == "qwen_design":
            from tts_engine import resolve_hf_snapshot
            q_py = PROJECT_ROOT / "qwen-tts" / ".venv" / "Scripts" / "python.exe"
            q_snap, _ = resolve_hf_snapshot(
                PROJECT_ROOT / "qwen-tts" / "hf_cache",
                "models--Qwen--Qwen3-TTS-12Hz-1.7B-VoiceDesign",
            )
            if q_py.is_file() and q_snap is not None:
                return "qwen_design"
            logger.warning("qwen_design not installed; falling back to voxcpm zero-ref design.")
            return "voxcpm"
        return req

    from tts_engine import resolve_hf_snapshot
    q_py = PROJECT_ROOT / "qwen-tts" / ".venv" / "Scripts" / "python.exe"
    q_snap, _ = resolve_hf_snapshot(
        PROJECT_ROOT / "qwen-tts" / "hf_cache",
        "models--Qwen--Qwen3-TTS-12Hz-1.7B-VoiceDesign",
    )
    if q_py.is_file() and q_snap is not None:
        return "qwen_design"
    return "voxcpm"


def cast_voice_candidates(
    *,
    design_prompt: str,
    anchor_text: str = "",
    designer_engine: str | None = None,
    num_takes: int = 3,
    base_seed: int = 42,
    archetype_id: str = "",
    takes_dir: Path | None = None,
    cfg_value: float = 2.2,
    inference_timesteps: int = 16,
    temperature: float = 0.85,
) -> dict:
    """Generate `1..6` seeded candidate character voice takes from a text description."""
    from mo2_pipeline import _get_engine

    prompt = (design_prompt or "").strip()
    if not prompt and archetype_id:
        arch = get_voice_archetype(archetype_id)
        if arch:
            prompt = arch.design_prompt
            if not anchor_text:
                anchor_text = arch.anchor_text
    if not prompt:
        raise ValueError("请提供角色声线描述提示词（design_prompt）或选择一个天际角色原型。")

    spoken_anchor = (anchor_text or "").strip() or DEFAULT_ANCHOR_TEXT_ZH
    eff_engine_name = resolve_preferred_designer_engine(designer_engine)
    eng = _get_engine(eff_engine_name)

    out_dir = Path(takes_dir or DEFAULT_DESIGN_TAKES_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)

    clamped_takes = max(1, min(6, int(num_takes)))
    stamp = int(datetime.now().timestamp() * 1000) % 100000000
    candidates: list[dict] = []

    for idx in range(clamped_takes):
        seed = int(base_seed) + idx * 73
        take_id = f"cast_{stamp}_t{idx + 1}_s{seed}"
        raw_wav = out_dir / f"{take_id}_raw.wav"
        clean_wav = out_dir / f"{take_id}.wav"

        ok = eng.design_voice(
            text=spoken_anchor,
            instruct=prompt,
            output_path=str(raw_wav),
            seed=seed,
            cfg_value=cfg_value,
            inference_timesteps=inference_timesteps,
            temperature=temperature,
        )
        if not ok or not raw_wav.is_file():
            detail = getattr(eng, "last_error", "") or "unknown synthesis error"
            raw_wav.unlink(missing_ok=True)
            raise RuntimeError(f"Voice Design synthesis failed ({eff_engine_name}): {detail}")

        stats = polish_seed_wav(raw_wav, clean_wav)
        raw_wav.unlink(missing_ok=True)
        if stats is None or not clean_wav.is_file():
            stats = analyze_wav_acoustics(clean_wav) or {}

        candidates.append({
            "take_id": take_id,
            "take_index": idx + 1,
            "seed": seed,
            "designer_engine": eff_engine_name,
            "design_prompt": prompt,
            "anchor_text": spoken_anchor,
            "archetype_id": archetype_id,
            "wav_path": str(clean_wav.resolve()),
            "acoustics": stats,
        })

    return {
        "ok": True,
        "designer_engine": eff_engine_name,
        "design_prompt": prompt,
        "anchor_text": spoken_anchor,
        "archetype_id": archetype_id,
        "candidates": candidates,
    }
