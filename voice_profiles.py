"""Per-VoiceType cloning profiles and Skyrim Chinese pronunciation dictionary.

Shared by both the Web UI ("音色克隆调优台") and the Antigravity Agent Skill
(`icv_ctl.py`) so human slider edits and AI closed-loop tuning read and write
the exact same `<output_mod_dir>/voice_profiles.json` file.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import re
from pathlib import Path

from utils import StateFileError, read_state

VOICE_PROFILES_FILENAME = "voice_profiles.json"

VALID_REFERENCE_MODES = ("auto", "voice_bank", "per_line", "designed")
VALID_CLONING_MODES = ("controllable", "ultimate")
VALID_SPEED_MODES = ("fixed", "dynamic")
VALID_FX_PRESETS = ("auto", "none", "helmet_muffled", "ghost_ethereal", "daedric_overlord", "cave_reverb")


@dataclass
class VoiceProfile:
    """Cloning and post-processing recipe for a VoiceType (or global default)."""

    engine: str = ""                 # "" = inherit session engine
    reference_mode: str = "voice_bank"  # "voice_bank" | "auto" | "per_line" | "designed"
    cloning_mode: str = "controllable"  # "controllable" | "ultimate" (prosody+transcript continuation)
    designed_voice_id: str = ""      # ID in DesignedVoiceStore when reference_mode == "designed"
    custom_ref_path: str = ""        # Optional explicit WAV file path for custom timbre reference
    custom_bank_stems: list[str] = field(default_factory=list)
    use_line_emotion: bool = True    # on IndexTTS2 + voice_bank: pass line audio as emo prompt
    emotion_alpha: float = 0.75
    emo_vector: list[float] | None = None
    reuse_duplicates: bool = False
    acting_refs: dict[str, dict] = field(default_factory=dict)
    age_note: str = ""
    texture: str = ""
    pitch_min: float = 0
    pitch_max: float = 0
    adaptive_room: bool = False
    early_echo: bool = True
    control: str = ""                # natural-language delivery style for VoxCPM2/CosyVoice3/IndexTTS2
    cfg_value: float = 2.1           # VoxCPM2 CFG guidance scale (1.0 - 3.5)
    inference_timesteps: int = 8     # VoxCPM2 diffusion steps (4 - 25)
    denoise: bool = False            # ZipEnhancer reference speech enhancement
    use_cn_anchor: bool = True       # VoxCPM2 cross-lingual Chinese anchor merge_prompt_cache
    speed_mode: str = "fixed"        # "fixed" | "dynamic"
    speed: float = 1.0
    fx_preset: str = "none"          # "none" | "auto" | "helmet_muffled" | "ghost_ethereal" | ...
    reverb_mix: float = 1.0          # spatial/convolution reverb wet intensity multiplier (0.0 - 2.0)
    spatial_match: bool = True       # auto-restore wet reverb tail & bypass dry CN anchor on reverberant originals
    loudness_match: bool = True      # match generated WAV RMS/LUFS to original reference

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict | None) -> "VoiceProfile":
        if not data:
            return cls()
        known = cls.__dataclass_fields__.keys()
        filtered = {k: v for k, v in data.items() if k in known}
        return cls(**filtered)

    def manifest_signature(self) -> dict:
        """Non-default profile knobs that change audio output — tracked in GenerationManifest."""
        sig: dict = {}
        if self.engine:
            sig["profile_engine"] = self.engine
        if self.reference_mode != "per_line":
            sig["ref_mode"] = self.reference_mode
        if self.designed_voice_id:
            sig["designed_voice"] = self.designed_voice_id
        if self.custom_ref_path:
            sig["custom_ref"] = Path(self.custom_ref_path).name
        if self.cloning_mode != "controllable":
            sig["cloning_mode"] = self.cloning_mode
        if self.custom_bank_stems:
            sig["bank_stems"] = ",".join(sorted(self.custom_bank_stems))
        if self.age_note or self.texture:
            sig["identity"] = [self.age_note, self.texture]
        if self.acting_refs.get("base"):
            sig["base_sha"] = self.acting_refs["base"]["sha"]
        if self.adaptive_room:
            sig["adaptive_room"] = True
        if not self.early_echo:
            sig["early_echo"] = False
        if self.control:
            sig["control"] = self.control
        if self.emo_vector is not None:
            sig["emo_vec"] = [round(float(x), 3) for x in self.emo_vector]
        if round(self.cfg_value, 3) != 2.0:
            sig["cfg"] = round(self.cfg_value, 3)
        if self.inference_timesteps != 10:
            sig["steps"] = int(self.inference_timesteps)
        if self.denoise:
            sig["denoise"] = True
        if self.use_cn_anchor:
            sig["cn_anchor"] = True
        if self.speed_mode != "fixed":
            sig["speed_mode"] = self.speed_mode
        if round(self.speed, 3) != 1.0:
            sig["speed"] = round(self.speed, 3)
        if self.fx_preset not in ("", "none"):
            sig["fx"] = self.fx_preset
        if round(self.reverb_mix, 2) != 1.0:
            sig["reverb_mix"] = round(self.reverb_mix, 2)
        if not self.spatial_match:
            sig["spatial_match"] = False
        if self.loudness_match:
            sig["lufs"] = True
        return sig


def profile_key(plugin: str, voice_type: str) -> str:
    p = (plugin or "").strip().lower()
    vt = (voice_type or "").strip().lower()
    if not p:
        return vt or "_default"
    return f"{p}/{vt}"


class VoiceProfileStore:
    """Persists global default + per-(plugin, voice_type) cloning profiles."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.default_profile: VoiceProfile = VoiceProfile()
        self.profiles: dict[str, VoiceProfile] = {}
        self.pronunciation_overrides: dict[str, str] = {}

    @classmethod
    def load(cls, output_mod_dir: Path) -> "VoiceProfileStore":
        path = Path(output_mod_dir) / VOICE_PROFILES_FILENAME
        store = cls(path)
        raw = read_state(path)
        try:
            store.default_profile = VoiceProfile.from_dict(raw.get("default"))
            for k, v in (raw.get("profiles") or {}).items():
                store.profiles[k.lower()] = VoiceProfile.from_dict(v)
            store.pronunciation_overrides = dict(raw.get("pronunciation_overrides") or {})
        except (AttributeError, ValueError, TypeError) as exc:
            raise StateFileError(f"{path} 中的角色配方无效（{exc}）。请修复该文件，或改名备份后重试。") from exc
        return store

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "default": self.default_profile.to_dict(),
            "profiles": {k: v.to_dict() for k, v in sorted(self.profiles.items())},
            "pronunciation_overrides": self.pronunciation_overrides,
        }
        from director_audio import save_json
        save_json(self.path, payload)

    def resolve(self, plugin: str, voice_type: str) -> VoiceProfile:
        exact = self.profiles.get(profile_key(plugin, voice_type))
        if exact is not None:
            return exact
        vt_only = self.profiles.get((voice_type or "").strip().lower())
        if vt_only is not None:
            return vt_only
        return self.default_profile

    def set_profile(self, plugin: str, voice_type: str, profile: VoiceProfile) -> None:
        key = profile_key(plugin, voice_type)
        if key == "_default":
            self.default_profile = profile
        else:
            self.profiles[key] = profile


# ---------------------------------------------------------------------------
# Skyrim Chinese Polyphone & Lore Pronunciation Disambiguation
# ---------------------------------------------------------------------------

# Maps compound phrases whose characters pypinyin or TTS models occasionally
# misread in isolation, ensuring Runalip FaceFX phonemes stay accurate.
SKYRIM_PINYIN_OVERRIDES: tuple[tuple[str, str], ...] = (
    ("潜行", "qian xing"),
    ("一行人", "yi xing ren"),
    ("同行", "tong xing"),
    ("修行", "xiu xing"),
    ("行省", "xing sheng"),
    ("银行", "yin hang"),
    ("重甲", "zhong jia"),
    ("负重", "fu zhong"),
    ("重击", "zhong ji"),
    ("重量", "zhong liang"),
    ("沉重", "chen zhong"),
    ("重伤", "zhong shang"),
    ("重新", "chong xin"),
    ("重返", "chong fan"),
    ("朝代", "chao dai"),
    ("王朝", "wang chao"),
    ("长老", "zhang lao"),
    ("首领", "shou ling"),
    ("还给", "huan gei"),
    ("归还", "gui huan"),
    ("偿还", "chang huan"),
    ("血脉", "xue mai"),
    ("鲜血", "xian xue"),
    ("流血", "liu xue"),
    ("吸血鬼", "xi xue gui"),
    ("尸鬼", "shi gui"),
    ("梭默", "suo mo"),
    ("弃誓者", "qi shi zhe"),
    ("龙裔", "long yi"),
    ("都瓦克因", "dou wa ke yin"),
    ("帕图纳克斯", "pa tu na ke si"),
    ("奥杜因", "ao du yin"),
    ("塞拉娜", "sai la na"),
    ("着火", "zhao huo"),
    ("藏身", "cang shen"),
    ("宝藏", "bao zang"),
    ("传奇", "chuan qi"),
    ("降临", "jiang lin"),
    ("投降", "tou xiang"),
    ("勉强", "mian qiang"),
    ("倔强", "jue jiang"),
    ("强迫", "qiang po"),
)


def apply_tts_text_overrides(text: str, custom_map: dict[str, str] | None = None) -> str:
    """Apply user/agent-supplied pronunciation or homophone substitutions before TTS."""
    if not text or not custom_map:
        return text
    out = text
    for src, dst in custom_map.items():
        if src and src in out:
            out = out.replace(src, dst)
    return out


def get_skyrim_pinyin(chinese_text: str) -> str:
    """Convert Chinese dialogue to toneless ASCII pinyin with Skyrim polyphone fixes."""
    from utils import get_pinyin_text

    if not chinese_text:
        return ""
    # Replace compound polyphones with ASCII placeholders prior to pypinyin
    working = chinese_text
    placeholders: list[tuple[str, str]] = []
    for idx, (phrase, py) in enumerate(SKYRIM_PINYIN_OVERRIDES):
        if phrase in working:
            token = f" ZZP{idx}ZZ "
            working = working.replace(phrase, token)
            placeholders.append((f"ZZP{idx}ZZ", py))

    if not placeholders:
        return get_pinyin_text(chinese_text)

    base_py = get_pinyin_text(working)
    for token, py in placeholders:
        base_py = base_py.replace(token, py)
    return re.sub(r"\s+", " ", base_py).strip()
