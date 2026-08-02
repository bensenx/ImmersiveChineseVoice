"""Synthetic MO2 instance builder for tests.

Builds a minimal-but-real MO2 layout in a temp directory so the whole Web UI
pipeline (build_work_list -> run_generation -> LIP -> pack) can be exercised
without a real Skyrim install, a real mod list, or a GPU.

Source voice files are plain ``.wav``: ``mod_scanner.AUDIO_EXTENSIONS`` accepts
them and ``utils.convert_audio_to_wav`` feeds them straight to FFmpeg, so there
is no need to build real ``.fuz`` archives just to have something to scan.

Audio is generated with the stdlib ``wave`` module — no numpy, no fixtures
checked into git.
"""
from __future__ import annotations

import array
import csv
import hashlib
import math
import wave
from dataclasses import dataclass, field
from pathlib import Path

SAMPLE_RATE = 22050


@dataclass(frozen=True)
class SandboxVoice:
    """One planted voice file and its translation."""
    mod: str
    plugin: str
    voice_type: str
    stem: str
    chinese_text: str

    @property
    def relative_path(self) -> Path:
        return Path("sound") / "voice" / self.plugin / self.voice_type / f"{self.stem}.wav"


@dataclass
class Sandbox:
    """A synthetic MO2 root plus the metadata a test needs to assert on."""
    root: Path
    csv_path: Path
    game_path: Path
    output_mod_dir: Path
    voices: list[SandboxVoice] = field(default_factory=list)
    #: Stem planted in both mods; ModB (higher in modlist.txt) must win.
    conflict_stem: str = ""
    conflict_winner_mod: str = "ModB"

    # -- convenience accessors used by tests ------------------------------

    @property
    def expected_stems(self) -> set[str]:
        """Stems that should survive conflict resolution (one per unique path)."""
        return {v.stem for v in self.voices}

    def fuz_path(self, voice: SandboxVoice) -> Path:
        return (self.output_mod_dir / "sound" / "voice" / voice.plugin
                / voice.voice_type / f"{voice.stem}.fuz")

    def wav_path(self, voice: SandboxVoice) -> Path:
        return (self.output_mod_dir / "_wav" / "sound" / "voice" / voice.plugin
                / voice.voice_type / f"{voice.stem}.wav")

    def fuz_mtimes(self) -> dict[str, float]:
        """stem -> mtime for every .fuz that currently exists."""
        return {
            v.stem: self.fuz_path(v).stat().st_mtime
            for v in self.voices
            if self.fuz_path(v).exists()
        }

    def voice(self, stem: str) -> SandboxVoice:
        for v in self.voices:
            if v.stem == stem:
                return v
        raise KeyError(f"No sandbox voice with stem {stem!r}")

    def rewrite_csv(self, overrides: dict[str, str]) -> None:
        """Change the Chinese text for the given stems and rewrite the CSV.

        Used by the "edited translation re-generates only that file" test.
        """
        for stem, text in overrides.items():
            idx = next(i for i, v in enumerate(self.voices) if v.stem == stem)
            self.voices[idx] = SandboxVoice(
                mod=self.voices[idx].mod,
                plugin=self.voices[idx].plugin,
                voice_type=self.voices[idx].voice_type,
                stem=stem,
                chinese_text=text,
            )
        _write_csv(self.csv_path, self.voices)


# ---------------------------------------------------------------------------
# Default content
# ---------------------------------------------------------------------------

# ModB sits above ModA in modlist.txt, so it wins the one overlapping file.
# Texts are deliberately ordinary sentences so the legacy tone-word filter has
# nothing to trip on if a test opts into it.
_DEFAULT_VOICES = [
    SandboxVoice("ModA", "a.esp", "femaleeventoned",
                 "dialoguegeneric_dgintimidate_0002a1b3_1", "你最好离我远一点。"),
    SandboxVoice("ModA", "a.esp", "femaleeventoned",
                 "dialoguegeneric_dgintimidate_0002a1b4_1", "我没有时间陪你闲聊。"),
    SandboxVoice("ModA", "a.esp", "femaleeventoned",
                 "dialoguefavorgeneric_favorwait_0004c2d1_1", "好的，我在这里等你回来。"),
    SandboxVoice("ModA", "a.esp", "_femaleuniqueonean",
                 "onean_oneangreet_00051f0a_1", "欢迎来到我的店铺，随便看看。"),
    SandboxVoice("ModB", "b.esp", "maleeventoned",
                 "bdialogue_bgreet_00071e11_1", "天佑吾王，旅人。"),
    SandboxVoice("ModB", "b.esp", "maleeventoned",
                 "bdialogue_bfarewell_00071e12_1", "路上小心，别惹上麻烦。"),
]

#: This file exists in BOTH mods at the same relative path. ModB is higher in
#: modlist.txt, so ModB's copy must win conflict resolution.
_CONFLICT_VOICE = SandboxVoice(
    "ModA", "a.esp", "femaleeventoned",
    "dialoguegeneric_dghello_0002a1c9_1", "有什么事吗？",
)


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------

def write_sine_wav(path: Path, seconds: float = 1.5, freq: float = 220.0) -> None:
    """Write a mono 16-bit PCM WAV. Valid input for FFmpeg and for FUZ packing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(seconds * SAMPLE_RATE)
    step = 2 * math.pi * freq / SAMPLE_RATE
    samples = array.array("h", (int(11000 * math.sin(step * i)) for i in range(n_frames)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(samples.tobytes())


def _write_csv(csv_path: Path, voices: list[SandboxVoice]) -> None:
    """Write a LazyVoiceFinder-shaped CSV.

    Column names match what build_coverage_index expects: 'File Name' plus one
    of CHINESE_TEXT_COLUMN_CANDIDATES. utf-8-sig per the project convention.
    """
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "File Name", "Plugin", "Voice Type", "Dialogue 1 - English",
        ])
        writer.writeheader()
        for v in voices:
            writer.writerow({
                "File Name": f"{v.stem}.fuz",
                "Plugin": v.plugin,
                "Voice Type": v.voice_type,
                "Dialogue 1 - English": v.chinese_text,
            })


def build_sandbox(root: Path, *, output_mod_name: str = "ChineseVoicePack_Auto") -> Sandbox:
    """Create a synthetic MO2 instance under `root` and return its description."""
    root = Path(root)
    game_path = root / "Game"
    (game_path / "Data").mkdir(parents=True, exist_ok=True)

    # ModOrganizer.ini — MO2Config.load() needs gamePath + selected_profile.
    (root / "ModOrganizer.ini").write_text(
        "[General]\n"
        "gameName=Skyrim Special Edition\n"
        f"gamePath={game_path}\n"
        "selected_profile=Default\n",
        encoding="utf-8",
    )

    # modlist.txt — top line is priority 0 (highest). ModB above ModA so it
    # wins the deliberately-overlapping file.
    profile_dir = root / "profiles" / "Default"
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "modlist.txt").write_text("+ModB\n+ModA\n", encoding="utf-8")

    voices = list(_DEFAULT_VOICES) + [_CONFLICT_VOICE]

    # Plant the loose voice files. Vary the pitch per voice type so a human
    # spot-checking a smoke run can tell the speakers apart. Uses a stable
    # digest rather than hash() — str hashing is salted per process.
    for v in voices:
        digest = int(hashlib.md5(v.voice_type.encode("utf-8")).hexdigest()[:4], 16)
        write_sine_wav(root / "mods" / v.mod / v.relative_path,
                       seconds=1.5, freq=200 + (digest % 8) * 40)

    # ModB's overriding copy of the conflict file — same relative path, and it
    # must be the one that ends up used as the reference audio.
    write_sine_wav(root / "mods" / "ModB" / _CONFLICT_VOICE.relative_path,
                   seconds=1.5, freq=660)

    csv_path = root / "LazyVoiceFinder_export.csv"
    _write_csv(csv_path, voices)

    return Sandbox(
        root=root,
        csv_path=csv_path,
        game_path=game_path,
        output_mod_dir=root / "mods" / output_mod_name,
        voices=voices,
        conflict_stem=_CONFLICT_VOICE.stem,
    )
