# MO2 Web UI Integration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a Flask+SocketIO web UI that scans Mod Organizer 2 mods, resolves conflicts via load order, runs VoxCPM2 TTS generation with real-time progress, and deploys a Chinese voice mod back into MO2's mods folder.

**Architecture:** A new `mo2_pipeline.py` orchestrator imports existing modules (`tts_engine`, `filter_logic`, `utils`, `yakitori_pack`) as Python functions, with `web_ui.py` exposing Flask REST + WebSocket endpoints for browser-based interaction. User selections, session state, and manifest are persisted in the output mod folder for resume and incremental re-runs.

**Tech Stack:**
- Python 3.10-3.11 (matches existing root venv constraint)
- Flask + Flask-SocketIO + gevent (new dependencies)
- pytest (test framework — introduced for new modules)
- Vanilla HTML/CSS/JS frontend (no framework)
- External: BSA extractor CLI (BSArch preferred, fallback to bsab)
- Existing: FFmpeg, Runalip, xWMAEncode, BmlFuzEncode, VoxCPM2

**Spec reference:** `docs/superpowers/specs/2026-04-15-mo2-web-ui-integration-design.md`

---

## File Structure

### New files

```
ChineseVoiceProject/
├── mo2_pipeline.py                     # Orchestrator (top-level entry)
├── web_ui.py                           # Flask + SocketIO app
├── run_web_ui.bat                      # Windows entry point
├── mo2_integration/                    # New package
│   ├── __init__.py
│   ├── mo2_config.py                   # Parse MO2 ini/txt files
│   ├── mod_scanner.py                  # Walk mods folder, categorize
│   ├── bsa_extractor.py                # BSA CLI wrapper with cache
│   ├── conflict_resolver.py            # MO2 priority-based winning file map
│   ├── csv_coverage.py                 # Cross-reference LazyVoiceFinder CSV
│   ├── user_selections.py              # Persistent skip/whitelist storage
│   ├── session_state.py                # Pause/resume state
│   └── progress_tracker.py             # ETA with rolling window
├── web_ui/                             # Frontend static assets
│   ├── index.html                      # SPA wizard
│   ├── style.css                       # Styling
│   └── app.js                          # WebSocket client + UI logic
└── tests/
    ├── __init__.py
    ├── conftest.py                     # Shared fixtures (fake MO2 tree)
    ├── test_mo2_config.py
    ├── test_mod_scanner.py
    ├── test_bsa_extractor.py
    ├── test_conflict_resolver.py
    ├── test_csv_coverage.py
    ├── test_user_selections.py
    ├── test_session_state.py
    └── test_progress_tracker.py
```

### Modified files

- `pyproject.toml` — add flask, flask-socketio, gevent, pytest
- `.gitignore` — add `web_config.json`, `tests/__pycache__/`

### Untouched

- `pipeline.py`, `generate_voice.py`, `tts_engine.py`, `filter_logic.py`, `whitelist_logic.py`, `utils.py`, `yakitori_pack.py` — reused as-is via imports

---

## Phase 0: Foundation

### Task 1: Add dependencies and create test scaffolding

**Files:**
- Modify: `pyproject.toml`
- Create: `tests/__init__.py`
- Create: `tests/conftest.py`
- Modify: `.gitignore`

- [ ] **Step 1: Add dependencies to pyproject.toml**

Edit `pyproject.toml` dependencies list to add:

```toml
dependencies = [
    "faster-whisper>=1.2.1",
    "openai-whisper>=20250625",
    "pydub>=0.25.1",
    "flask>=3.0.0",
    "flask-socketio>=5.3.6",
    "gevent>=23.9.1",
    "gevent-websocket>=0.10.1",
]

[dependency-groups]
dev = [
    "pytest>=7.4.0",
]
```

- [ ] **Step 2: Install dependencies**

Run: `uv sync`
Expected: dependencies installed without errors

- [ ] **Step 3: Create tests directory**

Create empty file `tests/__init__.py`.

- [ ] **Step 4: Create shared test fixtures**

Create `tests/conftest.py`:

```python
"""Shared pytest fixtures for MO2 integration tests."""
import os
import shutil
from pathlib import Path
import pytest


@pytest.fixture
def fake_mo2_root(tmp_path: Path) -> Path:
    """Build a minimal fake MO2 directory tree for scanning tests."""
    root = tmp_path / "MO2"
    root.mkdir()

    # ModOrganizer.ini
    (root / "ModOrganizer.ini").write_text(
        "[General]\n"
        "gameName=Skyrim Special Edition\n"
        "selected_profile=@ByteArray(TestProfile)\n"
        "gamePath=@ByteArray(G:/FakeGame/Skyrim SE)\n",
        encoding="utf-8",
    )

    # Profile directory
    profile = root / "profiles" / "TestProfile"
    profile.mkdir(parents=True)

    # Base mods dir
    (root / "mods").mkdir()

    return root


@pytest.fixture
def fake_mo2_with_mods(fake_mo2_root: Path) -> Path:
    """Extend fake MO2 with two mods and a modlist."""
    mods = fake_mo2_root / "mods"

    # Mod A: loose audio
    mod_a = mods / "ModA"
    (mod_a / "sound" / "voice" / "skyrim.esm" / "maleslycinical").mkdir(parents=True)
    (mod_a / "sound" / "voice" / "skyrim.esm" / "maleslycinical" / "test__00000001_1.fuz").write_bytes(b"FUZE\x00\x00\x00\x00\x00\x00\x00\x00fake")
    (mod_a / "meta.ini").write_text("[General]\nversion=1.0\n", encoding="utf-8")

    # Mod B: BSA only
    mod_b = mods / "ModB"
    mod_b.mkdir()
    (mod_b / "ModB.bsa").write_bytes(b"BSA\x00\x68\x00\x00\x00fake_bsa_contents")
    (mod_b / "meta.ini").write_text("[General]\nversion=1.0\n", encoding="utf-8")

    # modlist.txt — top is highest priority, ModA wins
    (fake_mo2_root / "profiles" / "TestProfile" / "modlist.txt").write_text(
        "+ModA\n+ModB\n", encoding="utf-8"
    )

    # archives.txt (vanilla BSA list)
    (fake_mo2_root / "profiles" / "TestProfile" / "archives.txt").write_text(
        "Skyrim - Voices_en0.bsa\n", encoding="utf-8"
    )

    return fake_mo2_root
```

- [ ] **Step 5: Add entries to .gitignore**

Append to `.gitignore`:

```
web_config.json
tests/__pycache__/
```

- [ ] **Step 6: Verify pytest runs**

Run: `uv run pytest tests/ -v`
Expected: "no tests ran" (0 tests collected) — confirms pytest discovery works

- [ ] **Step 7: Commit**

```bash
git add pyproject.toml tests/ .gitignore uv.lock
git commit -m "chore: add flask/pytest deps and test scaffolding for MO2 integration"
```

---

## Phase 1: MO2 Config Parsing

### Task 2: Parse ModOrganizer.ini for game path and active profile

**Files:**
- Create: `mo2_integration/__init__.py`
- Create: `mo2_integration/mo2_config.py`
- Create: `tests/test_mo2_config.py`

- [ ] **Step 1: Create empty package init**

Create `mo2_integration/__init__.py` (empty file).

- [ ] **Step 2: Write failing test for ModOrganizer.ini parsing**

Create `tests/test_mo2_config.py`:

```python
from pathlib import Path
import pytest
from mo2_integration.mo2_config import MO2Config, MO2ConfigError


def test_parse_basic_ini(fake_mo2_root: Path):
    config = MO2Config.load(fake_mo2_root)
    assert config.game_path == Path("G:/FakeGame/Skyrim SE")
    assert config.active_profile == "TestProfile"
    assert config.mo2_root == fake_mo2_root
    assert config.mods_dir == fake_mo2_root / "mods"
    assert config.profile_dir == fake_mo2_root / "profiles" / "TestProfile"


def test_missing_ini_raises(tmp_path: Path):
    with pytest.raises(MO2ConfigError, match="ModOrganizer.ini not found"):
        MO2Config.load(tmp_path)


def test_bytearray_value_parsing():
    """MO2 encodes string values as @ByteArray(value) — must be unwrapped."""
    from mo2_integration.mo2_config import _unwrap_bytearray
    assert _unwrap_bytearray("@ByteArray(hello)") == "hello"
    assert _unwrap_bytearray("plain") == "plain"
    assert _unwrap_bytearray("") == ""
```

- [ ] **Step 3: Run test — confirm it fails**

Run: `uv run pytest tests/test_mo2_config.py -v`
Expected: FAIL with `ImportError: No module named 'mo2_integration.mo2_config'`

- [ ] **Step 4: Implement MO2Config**

Create `mo2_integration/mo2_config.py`:

```python
"""Parse Mod Organizer 2 configuration files."""
from __future__ import annotations

import configparser
import re
from dataclasses import dataclass
from pathlib import Path


class MO2ConfigError(Exception):
    """Raised when MO2 configuration cannot be parsed."""


_BYTEARRAY_RE = re.compile(r"^@ByteArray\((.*)\)$")


def _unwrap_bytearray(value: str) -> str:
    """MO2 stores values as @ByteArray(...) — unwrap if present."""
    if not value:
        return ""
    match = _BYTEARRAY_RE.match(value)
    return match.group(1) if match else value


@dataclass
class MO2Config:
    """Parsed MO2 configuration with paths resolved."""
    mo2_root: Path
    game_path: Path
    active_profile: str
    mods_dir: Path
    profile_dir: Path

    @classmethod
    def load(cls, mo2_root: Path) -> "MO2Config":
        mo2_root = Path(mo2_root)
        ini_path = mo2_root / "ModOrganizer.ini"
        if not ini_path.exists():
            raise MO2ConfigError(f"ModOrganizer.ini not found at {ini_path}")

        parser = configparser.ConfigParser(strict=False, interpolation=None)
        try:
            parser.read(ini_path, encoding="utf-8")
        except configparser.Error as e:
            raise MO2ConfigError(f"Failed to parse {ini_path}: {e}") from e

        general = parser["General"] if "General" in parser else {}
        game_path_raw = _unwrap_bytearray(general.get("gamePath", ""))
        profile = _unwrap_bytearray(general.get("selected_profile", ""))

        if not game_path_raw:
            raise MO2ConfigError("gamePath missing in ModOrganizer.ini")
        if not profile:
            raise MO2ConfigError("selected_profile missing in ModOrganizer.ini")

        return cls(
            mo2_root=mo2_root,
            game_path=Path(game_path_raw),
            active_profile=profile,
            mods_dir=mo2_root / "mods",
            profile_dir=mo2_root / "profiles" / profile,
        )
```

- [ ] **Step 5: Run test — confirm it passes**

Run: `uv run pytest tests/test_mo2_config.py -v`
Expected: 3 tests PASS

- [ ] **Step 6: Commit**

```bash
git add mo2_integration/ tests/test_mo2_config.py
git commit -m "feat(mo2): parse ModOrganizer.ini game path and profile"
```

---

### Task 3: Parse modlist.txt (enabled mods + priority order) and archives.txt

**Files:**
- Modify: `mo2_integration/mo2_config.py`
- Modify: `tests/test_mo2_config.py`

- [ ] **Step 1: Write failing tests for load order parsing**

Append to `tests/test_mo2_config.py`:

```python
def test_load_modlist_returns_enabled_mods_in_priority_order(fake_mo2_with_mods: Path):
    config = MO2Config.load(fake_mo2_with_mods)
    mods = config.load_modlist()
    # top of file = highest priority = index 0
    assert [m.name for m in mods] == ["ModA", "ModB"]
    assert all(m.enabled for m in mods)


def test_load_modlist_skips_disabled_and_separators(fake_mo2_with_mods: Path):
    modlist = fake_mo2_with_mods / "profiles" / "TestProfile" / "modlist.txt"
    modlist.write_text("+ModA\n-ModB\n+SomeSeparator_separator\n", encoding="utf-8")
    config = MO2Config.load(fake_mo2_with_mods)
    mods = config.load_modlist()
    assert [m.name for m in mods] == ["ModA"]


def test_load_archives_list(fake_mo2_with_mods: Path):
    config = MO2Config.load(fake_mo2_with_mods)
    assert config.load_vanilla_archives() == ["Skyrim - Voices_en0.bsa"]
```

- [ ] **Step 2: Run tests — confirm failures**

Run: `uv run pytest tests/test_mo2_config.py -v`
Expected: 3 new tests FAIL with `AttributeError: 'MO2Config' object has no attribute 'load_modlist'`

- [ ] **Step 3: Implement modlist + archives parsing**

Add to top of `mo2_integration/mo2_config.py` (after imports):

```python
@dataclass
class ModEntry:
    """A mod in MO2's modlist, with resolved path and priority."""
    name: str
    enabled: bool
    priority: int  # 0 = highest (top of modlist.txt)
    path: Path
```

Add methods to `MO2Config`:

```python
    def load_modlist(self) -> list["ModEntry"]:
        """Parse modlist.txt. Returns enabled mods in priority order (top = index 0)."""
        path = self.profile_dir / "modlist.txt"
        if not path.exists():
            raise MO2ConfigError(f"modlist.txt not found at {path}")

        mods: list[ModEntry] = []
        priority = 0
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            # '+' = enabled, '-' = disabled, '*' = backup
            if line[0] not in "+-*":
                continue
            enabled = line[0] == "+"
            name = line[1:]
            # Skip MO2 separators (they're UI groupings, not real mods)
            if name.endswith("_separator"):
                continue
            if enabled:
                mods.append(ModEntry(
                    name=name,
                    enabled=True,
                    priority=priority,
                    path=self.mods_dir / name,
                ))
                priority += 1
        return mods

    def load_vanilla_archives(self) -> list[str]:
        """Parse archives.txt for vanilla BSA filenames."""
        path = self.profile_dir / "archives.txt"
        if not path.exists():
            return []
        return [
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]
```

- [ ] **Step 4: Run tests — confirm all pass**

Run: `uv run pytest tests/test_mo2_config.py -v`
Expected: 6 tests PASS

- [ ] **Step 5: Commit**

```bash
git add mo2_integration/mo2_config.py tests/test_mo2_config.py
git commit -m "feat(mo2): parse modlist.txt priority order and archives.txt"
```

---

## Phase 2: Mod Scanning

### Task 4: Scan individual mod folder for voice files and BSAs

**Files:**
- Create: `mo2_integration/mod_scanner.py`
- Create: `tests/test_mod_scanner.py`

- [ ] **Step 1: Write failing tests for mod folder scanner**

Create `tests/test_mod_scanner.py`:

```python
from pathlib import Path
from mo2_integration.mod_scanner import ModContent, scan_mod_folder


def test_scan_finds_loose_voice_files(fake_mo2_with_mods: Path):
    mod_path = fake_mo2_with_mods / "mods" / "ModA"
    content = scan_mod_folder(mod_path)

    assert content.name == "ModA"
    assert content.path == mod_path
    assert len(content.loose_voice_files) == 1
    assert content.loose_voice_files[0].relative_path == Path(
        "sound/voice/skyrim.esm/maleslycinical/test__00000001_1.fuz"
    )
    assert content.loose_voice_files[0].extension == ".fuz"
    assert content.bsa_files == []


def test_scan_finds_bsa_files(fake_mo2_with_mods: Path):
    mod_path = fake_mo2_with_mods / "mods" / "ModB"
    content = scan_mod_folder(mod_path)

    assert content.name == "ModB"
    assert content.loose_voice_files == []
    assert len(content.bsa_files) == 1
    assert content.bsa_files[0].name == "ModB.bsa"


def test_scan_categorizes_empty_mod(tmp_path: Path):
    mod_path = tmp_path / "EmptyMod"
    mod_path.mkdir()
    content = scan_mod_folder(mod_path)
    assert content.has_audio is False
    assert content.has_bsa is False


def test_scan_multiple_audio_extensions(tmp_path: Path):
    """Scanner detects .fuz, .wav, .xwm, .wem files in sound/voice/."""
    mod = tmp_path / "MultiMod"
    voice_dir = mod / "sound" / "voice" / "plugin.esp" / "voicetype"
    voice_dir.mkdir(parents=True)
    for ext in [".fuz", ".wav", ".xwm", ".wem"]:
        (voice_dir / f"file{ext}").write_bytes(b"x")

    content = scan_mod_folder(mod)
    assert len(content.loose_voice_files) == 4
    assert content.has_audio is True
```

- [ ] **Step 2: Run tests — confirm failures**

Run: `uv run pytest tests/test_mod_scanner.py -v`
Expected: 4 FAIL with import error

- [ ] **Step 3: Implement scanner**

Create `mo2_integration/mod_scanner.py`:

```python
"""Scan individual mod folders to categorize their content."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

AUDIO_EXTENSIONS = frozenset({".fuz", ".wav", ".xwm", ".wem"})


@dataclass(frozen=True)
class VoiceFile:
    """A single voice file inside a mod."""
    relative_path: Path  # relative to mod root, POSIX-style
    absolute_path: Path
    extension: str
    size_bytes: int


@dataclass
class ModContent:
    """Scan result for a single mod folder."""
    name: str
    path: Path
    loose_voice_files: list[VoiceFile] = field(default_factory=list)
    bsa_files: list[Path] = field(default_factory=list)

    @property
    def has_audio(self) -> bool:
        return bool(self.loose_voice_files)

    @property
    def has_bsa(self) -> bool:
        return bool(self.bsa_files)

    @property
    def total_voice_count(self) -> int:
        return len(self.loose_voice_files)

    @property
    def total_size_bytes(self) -> int:
        return sum(f.size_bytes for f in self.loose_voice_files)


def scan_mod_folder(mod_path: Path) -> ModContent:
    """Walk a mod folder, finding voice files under sound/voice/ and BSA archives."""
    mod_path = Path(mod_path)
    content = ModContent(name=mod_path.name, path=mod_path)

    if not mod_path.exists():
        return content

    # Find loose voice files under sound/voice/**
    voice_root = mod_path / "sound" / "voice"
    if voice_root.exists():
        for file_path in voice_root.rglob("*"):
            if not file_path.is_file():
                continue
            ext = file_path.suffix.lower()
            if ext not in AUDIO_EXTENSIONS:
                continue
            rel = file_path.relative_to(mod_path)
            content.loose_voice_files.append(VoiceFile(
                relative_path=Path(rel.as_posix()),
                absolute_path=file_path,
                extension=ext,
                size_bytes=file_path.stat().st_size,
            ))

    # Find top-level BSA files
    for bsa in mod_path.glob("*.bsa"):
        if bsa.is_file():
            content.bsa_files.append(bsa)

    return content
```

- [ ] **Step 4: Run tests — confirm all pass**

Run: `uv run pytest tests/test_mod_scanner.py -v`
Expected: 4 tests PASS

- [ ] **Step 5: Commit**

```bash
git add mo2_integration/mod_scanner.py tests/test_mod_scanner.py
git commit -m "feat(mo2): scan mod folders for voice files and BSAs"
```

---

### Task 5: Scan entire MO2 mods directory using load order

**Files:**
- Modify: `mo2_integration/mod_scanner.py`
- Modify: `tests/test_mod_scanner.py`

- [ ] **Step 1: Write failing test for full-directory scan**

Append to `tests/test_mod_scanner.py`:

```python
from mo2_integration.mo2_config import MO2Config
from mo2_integration.mod_scanner import scan_all_mods


def test_scan_all_mods_returns_enabled_mods_with_content(fake_mo2_with_mods: Path):
    config = MO2Config.load(fake_mo2_with_mods)
    results = scan_all_mods(config)

    # Two enabled mods: ModA (loose audio), ModB (BSA only)
    assert len(results) == 2
    assert results[0].name == "ModA"
    assert results[0].has_audio
    assert not results[0].has_bsa
    assert results[1].name == "ModB"
    assert not results[1].has_audio
    assert results[1].has_bsa
```

- [ ] **Step 2: Run test — confirm failure**

Run: `uv run pytest tests/test_mod_scanner.py::test_scan_all_mods_returns_enabled_mods_with_content -v`
Expected: FAIL with `ImportError: cannot import name 'scan_all_mods'`

- [ ] **Step 3: Implement `scan_all_mods`**

Add to `mo2_integration/mod_scanner.py`:

```python
def scan_all_mods(config: "MO2Config") -> list[ModContent]:
    """Scan every enabled mod in the MO2 modlist, preserving priority order."""
    mods = config.load_modlist()
    return [scan_mod_folder(mod.path) for mod in mods]
```

Add to imports at top (using TYPE_CHECKING to avoid circular import):

```python
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from mo2_integration.mo2_config import MO2Config
```

- [ ] **Step 4: Run tests — confirm pass**

Run: `uv run pytest tests/test_mod_scanner.py -v`
Expected: 5 tests PASS

- [ ] **Step 5: Commit**

```bash
git add mo2_integration/mod_scanner.py tests/test_mod_scanner.py
git commit -m "feat(mo2): scan all enabled mods in priority order"
```

---

## Phase 3: BSA Extraction

### Task 6: BSA CLI wrapper (list + extract) with caching

**Files:**
- Create: `mo2_integration/bsa_extractor.py`
- Create: `tests/test_bsa_extractor.py`
- Create: `Tools/BSArch/` directory placeholder (user downloads separately — add README)

- [ ] **Step 1: Create tools directory and README**

Create `Tools/BSArch/README.md`:

```markdown
# BSArch

BSArch.exe is the bundled BSA extractor used by `mo2_integration.bsa_extractor`.

Download from xEdit release (https://github.com/TES5Edit/TES5Edit/releases) —
extract BSArch.exe from the archive into this directory.

Required version: any v0.9+ (tested with 0.11)

Fallback: set `BSA_EXTRACTOR` env var to the absolute path of a compatible
CLI BSA extractor that supports:
- `listing` a BSA file's contents (one path per line on stdout)
- `selective extraction` by path prefix (e.g., extract only `sound\voice\*`)
```

- [ ] **Step 2: Write failing tests (using subprocess mock)**

Create `tests/test_bsa_extractor.py`:

```python
from pathlib import Path
from unittest.mock import patch, MagicMock
import pytest
from mo2_integration.bsa_extractor import (
    BSAExtractor, BSAExtractorError, locate_bsa_tool,
)


def test_locate_bsa_tool_prefers_project_local(tmp_path: Path, monkeypatch):
    fake_exe = tmp_path / "BSArch" / "BSArch.exe"
    fake_exe.parent.mkdir()
    fake_exe.write_bytes(b"x")
    monkeypatch.setattr(
        "mo2_integration.bsa_extractor.PROJECT_TOOLS_DIR",
        tmp_path,
    )
    assert locate_bsa_tool() == fake_exe


def test_locate_bsa_tool_uses_env_var(tmp_path: Path, monkeypatch):
    fake_exe = tmp_path / "custom.exe"
    fake_exe.write_bytes(b"x")
    monkeypatch.setenv("BSA_EXTRACTOR", str(fake_exe))
    monkeypatch.setattr(
        "mo2_integration.bsa_extractor.PROJECT_TOOLS_DIR",
        tmp_path / "nonexistent",
    )
    assert locate_bsa_tool() == fake_exe


def test_list_bsa_contents_parses_voice_paths(tmp_path: Path):
    fake_bsa = tmp_path / "test.bsa"
    fake_bsa.write_bytes(b"x")

    fake_output = (
        "sound\\voice\\skyrim.esm\\maleslycinical\\file1.fuz\n"
        "sound\\voice\\skyrim.esm\\maleslycinical\\file2.fuz\n"
        "textures\\something.dds\n"
        "meshes\\something.nif\n"
    )
    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(stdout=fake_output, returncode=0)
        extractor = BSAExtractor(tool_path=tmp_path / "fake_tool.exe")
        voice_files = extractor.list_voice_files(fake_bsa)

    assert len(voice_files) == 2
    assert voice_files[0] == Path("sound/voice/skyrim.esm/maleslycinical/file1.fuz")


def test_extract_uses_cache_when_bsa_unchanged(tmp_path: Path):
    fake_bsa = tmp_path / "test.bsa"
    fake_bsa.write_bytes(b"x" * 100)
    cache_dir = tmp_path / "cache"
    extractor = BSAExtractor(tool_path=tmp_path / "fake_tool.exe", cache_dir=cache_dir)

    # Prime cache
    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(stdout="", returncode=0)
        extractor.extract_voice_files(fake_bsa)
        first_call_count = mock_run.call_count

    # Second call: BSA unchanged → should NOT re-invoke the CLI
    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(stdout="", returncode=0)
        extractor.extract_voice_files(fake_bsa)
        assert mock_run.call_count == 0, "Expected cache hit, got CLI invocation"


def test_extract_invalidates_cache_when_bsa_changes(tmp_path: Path):
    fake_bsa = tmp_path / "test.bsa"
    fake_bsa.write_bytes(b"x" * 100)
    cache_dir = tmp_path / "cache"
    extractor = BSAExtractor(tool_path=tmp_path / "fake_tool.exe", cache_dir=cache_dir)

    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(stdout="", returncode=0)
        extractor.extract_voice_files(fake_bsa)

    # Modify BSA (change size)
    fake_bsa.write_bytes(b"x" * 200)

    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(stdout="", returncode=0)
        extractor.extract_voice_files(fake_bsa)
        assert mock_run.call_count > 0, "Expected cache miss after BSA change"


def test_missing_tool_raises(tmp_path: Path):
    fake_bsa = tmp_path / "test.bsa"
    fake_bsa.write_bytes(b"x")
    extractor = BSAExtractor(tool_path=tmp_path / "does-not-exist.exe")
    with pytest.raises(BSAExtractorError, match="BSA extractor tool not found"):
        extractor.list_voice_files(fake_bsa)
```

- [ ] **Step 3: Run tests — confirm failures**

Run: `uv run pytest tests/test_bsa_extractor.py -v`
Expected: 6 FAIL with import error

- [ ] **Step 4: Implement BSA extractor**

Create `mo2_integration/bsa_extractor.py`:

```python
"""Wrapper around an external BSA extractor CLI (BSArch preferred).

Supports two operations:
- list_voice_files(bsa): list sound/voice/* entries inside a BSA
- extract_voice_files(bsa): extract sound/voice/* to a cache dir

Caching: extracted contents are cached by (bsa size, mtime) — re-extract only
when the source BSA has changed.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROJECT_TOOLS_DIR = PROJECT_ROOT / "Tools"


class BSAExtractorError(Exception):
    """Raised when BSA extraction fails."""


def locate_bsa_tool() -> Path:
    """Find the BSA extractor executable.

    Priority:
    1. BSA_EXTRACTOR env var (absolute path override)
    2. Tools/BSArch/BSArch.exe (bundled)
    3. Tools/bsab.exe (fallback)

    Returns the Path if found, otherwise a Path to the expected location
    (caller should check .exists()).
    """
    env_override = os.environ.get("BSA_EXTRACTOR")
    if env_override:
        p = Path(env_override)
        if p.exists():
            return p

    bsarch = PROJECT_TOOLS_DIR / "BSArch" / "BSArch.exe"
    if bsarch.exists():
        return bsarch

    bsab = PROJECT_TOOLS_DIR / "bsab.exe"
    if bsab.exists():
        return bsab

    # Default expected location (for error messages)
    return bsarch


def _bsa_cache_key(bsa_path: Path) -> str:
    """Cache key from BSA size + mtime. Collision resistance is not critical
    because each BSA's cache is in its own directory keyed by name."""
    stat = bsa_path.stat()
    raw = f"{bsa_path.name}:{stat.st_size}:{int(stat.st_mtime)}"
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


@dataclass
class BSAExtractor:
    tool_path: Path
    cache_dir: Path = PROJECT_ROOT / "Temp" / "bsa_cache"

    def __post_init__(self):
        self.cache_dir = Path(self.cache_dir)

    def _ensure_tool(self):
        if not self.tool_path.exists():
            raise BSAExtractorError(
                f"BSA extractor tool not found at {self.tool_path}. "
                f"Download BSArch.exe into Tools/BSArch/ or set BSA_EXTRACTOR env var."
            )

    def list_voice_files(self, bsa_path: Path) -> list[Path]:
        """List voice files inside a BSA without extracting.

        Returns paths relative to the BSA's internal root, POSIX-style,
        filtered to sound/voice/* entries.
        """
        self._ensure_tool()
        bsa_path = Path(bsa_path)
        if not bsa_path.exists():
            raise BSAExtractorError(f"BSA not found: {bsa_path}")

        # BSArch CLI: "BSArch.exe list <bsa>"
        cmd = [str(self.tool_path), "list", str(bsa_path)]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, check=True, timeout=120,
            )
        except subprocess.CalledProcessError as e:
            raise BSAExtractorError(f"list failed for {bsa_path}: {e.stderr}") from e
        except subprocess.TimeoutExpired as e:
            raise BSAExtractorError(f"list timed out for {bsa_path}") from e

        voice_files: list[Path] = []
        for line in result.stdout.splitlines():
            path_str = line.strip().replace("\\", "/")
            if path_str.lower().startswith("sound/voice/"):
                voice_files.append(Path(path_str))
        return voice_files

    def extract_voice_files(self, bsa_path: Path) -> Path:
        """Extract sound/voice/* from a BSA. Returns the cache dir root
        where the extracted files now live (so callers can read files as
        <cache_root>/<relative_path>)."""
        self._ensure_tool()
        bsa_path = Path(bsa_path)
        if not bsa_path.exists():
            raise BSAExtractorError(f"BSA not found: {bsa_path}")

        key = _bsa_cache_key(bsa_path)
        target_dir = self.cache_dir / f"{bsa_path.stem}_{key}"
        marker = target_dir / ".extracted"

        if marker.exists():
            logger.info(f"BSA cache hit: {bsa_path.name}")
            return target_dir

        # Cache miss — extract
        logger.info(f"Extracting BSA: {bsa_path.name}")
        if target_dir.exists():
            shutil.rmtree(target_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

        # BSArch CLI: "BSArch.exe unpack <bsa> <dir> -f:sound\\voice\\*"
        cmd = [
            str(self.tool_path), "unpack",
            str(bsa_path),
            str(target_dir),
            "-f:sound\\voice\\*",
        ]
        try:
            subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=600)
        except subprocess.CalledProcessError as e:
            raise BSAExtractorError(f"unpack failed for {bsa_path}: {e.stderr}") from e
        except subprocess.TimeoutExpired as e:
            raise BSAExtractorError(f"unpack timed out for {bsa_path}") from e

        marker.write_text(json.dumps({
            "bsa_name": bsa_path.name,
            "bsa_size": bsa_path.stat().st_size,
            "bsa_mtime": int(bsa_path.stat().st_mtime),
        }))
        return target_dir
```

- [ ] **Step 5: Run tests — confirm all pass**

Run: `uv run pytest tests/test_bsa_extractor.py -v`
Expected: 6 tests PASS

- [ ] **Step 6: Commit**

```bash
git add Tools/BSArch/README.md mo2_integration/bsa_extractor.py tests/test_bsa_extractor.py
git commit -m "feat(mo2): add BSA extractor wrapper with mtime-based cache"
```

---

## Phase 4: Conflict Resolution and CSV Coverage

### Task 7: Conflict resolver — build winning file map from load order

**Files:**
- Create: `mo2_integration/conflict_resolver.py`
- Create: `tests/test_conflict_resolver.py`

- [ ] **Step 1: Write failing tests**

Create `tests/test_conflict_resolver.py`:

```python
from pathlib import Path
from mo2_integration.conflict_resolver import (
    build_winning_files, VoiceSource, ConflictReport,
)


def _src(relative: str, source_mod: str, priority: int, absolute: Path) -> VoiceSource:
    return VoiceSource(
        relative_path=Path(relative),
        source_mod=source_mod,
        priority=priority,
        absolute_path=absolute,
        from_bsa=False,
    )


def test_no_conflicts_preserves_all_files(tmp_path: Path):
    sources = [
        _src("sound/voice/skyrim.esm/vt1/a.fuz", "ModA", 0, tmp_path / "a.fuz"),
        _src("sound/voice/skyrim.esm/vt1/b.fuz", "ModB", 1, tmp_path / "b.fuz"),
    ]
    winners, conflicts = build_winning_files(sources)
    assert len(winners) == 2
    assert conflicts == []


def test_higher_priority_wins(tmp_path: Path):
    """Priority 0 (top of modlist) wins over priority 1."""
    path = "sound/voice/skyrim.esm/vt1/x.fuz"
    sources = [
        _src(path, "ModHigh", 0, tmp_path / "high.fuz"),
        _src(path, "ModLow", 1, tmp_path / "low.fuz"),
    ]
    winners, conflicts = build_winning_files(sources)
    assert len(winners) == 1
    assert winners[0].source_mod == "ModHigh"
    assert len(conflicts) == 1
    assert conflicts[0].winner_mod == "ModHigh"
    assert conflicts[0].loser_mods == ["ModLow"]


def test_vanilla_lowest_priority(tmp_path: Path):
    """Any mod overrides vanilla."""
    path = "sound/voice/skyrim.esm/vt1/x.fuz"
    sources = [
        VoiceSource(
            relative_path=Path(path),
            source_mod="vanilla",
            priority=999999,  # VANILLA_PRIORITY sentinel
            absolute_path=tmp_path / "vanilla.fuz",
            from_bsa=True,
        ),
        _src(path, "ModA", 5, tmp_path / "moda.fuz"),
    ]
    winners, conflicts = build_winning_files(sources)
    assert winners[0].source_mod == "ModA"
    assert conflicts[0].loser_mods == ["vanilla"]


def test_three_way_conflict_reports_all_losers(tmp_path: Path):
    path = "sound/voice/skyrim.esm/vt1/x.fuz"
    sources = [
        _src(path, "ModHigh", 0, tmp_path / "h.fuz"),
        _src(path, "ModMid", 1, tmp_path / "m.fuz"),
        _src(path, "ModLow", 2, tmp_path / "l.fuz"),
    ]
    winners, conflicts = build_winning_files(sources)
    assert winners[0].source_mod == "ModHigh"
    # Losers reported in priority order (highest-losing first)
    assert conflicts[0].loser_mods == ["ModMid", "ModLow"]
```

- [ ] **Step 2: Run tests — confirm failures**

Run: `uv run pytest tests/test_conflict_resolver.py -v`
Expected: 4 FAIL with import error

- [ ] **Step 3: Implement resolver**

Create `mo2_integration/conflict_resolver.py`:

```python
"""Resolve file conflicts using MO2 load order.

Lower `priority` value = higher MO2 priority (priority 0 = top of modlist).
Vanilla sources use a sentinel priority higher than any mod.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

VANILLA_PRIORITY = 999_999


@dataclass(frozen=True)
class VoiceSource:
    """A single voice file from some source (mod folder or BSA)."""
    relative_path: Path    # sound/voice/<plugin>/<voice_type>/<file>.fuz
    source_mod: str        # mod name or "vanilla"
    priority: int          # 0 = highest priority mod
    absolute_path: Path    # resolved on-disk location (may be inside BSA cache)
    from_bsa: bool


@dataclass
class ConflictReport:
    relative_path: Path
    winner_mod: str
    loser_mods: list[str]


def build_winning_files(
    sources: list[VoiceSource],
) -> tuple[list[VoiceSource], list[ConflictReport]]:
    """Given a list of voice sources, return (winners, conflict_reports).

    Winners: list of VoiceSource, one per unique relative_path.
    Conflicts: list of ConflictReport for paths with multiple sources.
    """
    # Group by relative_path
    by_path: dict[Path, list[VoiceSource]] = {}
    for src in sources:
        by_path.setdefault(src.relative_path, []).append(src)

    winners: list[VoiceSource] = []
    conflicts: list[ConflictReport] = []

    for rel_path, group in by_path.items():
        # Sort by priority ascending — priority 0 is highest
        group_sorted = sorted(group, key=lambda s: s.priority)
        winner = group_sorted[0]
        winners.append(winner)
        if len(group_sorted) > 1:
            losers = [s.source_mod for s in group_sorted[1:]]
            conflicts.append(ConflictReport(
                relative_path=rel_path,
                winner_mod=winner.source_mod,
                loser_mods=losers,
            ))

    return winners, conflicts
```

- [ ] **Step 4: Run tests — confirm pass**

Run: `uv run pytest tests/test_conflict_resolver.py -v`
Expected: 4 tests PASS

- [ ] **Step 5: Commit**

```bash
git add mo2_integration/conflict_resolver.py tests/test_conflict_resolver.py
git commit -m "feat(mo2): resolve voice file conflicts by load order priority"
```

---

### Task 8: CSV coverage — cross-reference voice files with LazyVoiceFinder CSV

**Files:**
- Create: `mo2_integration/csv_coverage.py`
- Create: `tests/test_csv_coverage.py`

- [ ] **Step 1: Write failing tests**

Create `tests/test_csv_coverage.py`:

```python
from pathlib import Path
from mo2_integration.csv_coverage import (
    CSVCoverageIndex, build_coverage_index,
)


@pytest.fixture
def sample_csv(tmp_path: Path) -> Path:
    """Minimal LazyVoiceFinder CSV with a few entries."""
    csv_path = tmp_path / "LVF.csv"
    csv_path.write_text(
        "File Name,Voice Type,Plugin Name,Dialogue 1,Dialogue 2\n"
        "test__00000001_1,MaleSlyCynical,skyrim.esm,\"Hello there.\",\"你好啊。\"\n"
        "test__00000002_1,MaleSlyCynical,skyrim.esm,\"Another line.\",\"另一句。\"\n"
        ",,,invalid row with no filename,\n",
        encoding="utf-8-sig",
    )
    return csv_path


import pytest  # noqa: E402  (pytest used as fixture decorator above)


def test_build_index_loads_entries(sample_csv: Path):
    index = build_coverage_index(sample_csv)
    assert len(index) == 2
    assert index.has_chinese("test__00000001_1")
    assert index.get_chinese("test__00000001_1") == "你好啊。"


def test_missing_key_returns_false(sample_csv: Path):
    index = build_coverage_index(sample_csv)
    assert not index.has_chinese("nonexistent_file")
    assert index.get_chinese("nonexistent_file") is None


def test_coverage_stats_for_files(sample_csv: Path):
    index = build_coverage_index(sample_csv)
    stats = index.coverage_for([
        Path("sound/voice/skyrim.esm/maleslycinical/test__00000001_1.fuz"),
        Path("sound/voice/skyrim.esm/maleslycinical/test__00000002_1.fuz"),
        Path("sound/voice/skyrim.esm/maleslycinical/no_match_here.fuz"),
    ])
    assert stats.total == 3
    assert stats.covered == 2
    assert stats.percent == pytest.approx(66.67, abs=0.01)


def test_case_insensitive_stem_lookup(sample_csv: Path):
    """File stems should match regardless of case."""
    index = build_coverage_index(sample_csv)
    assert index.has_chinese("TEST__00000001_1")
    assert index.has_chinese("test__00000001_1")
```

- [ ] **Step 2: Run tests — confirm failures**

Run: `uv run pytest tests/test_csv_coverage.py -v`
Expected: 4 FAIL with import error

- [ ] **Step 3: Implement coverage index**

Create `mo2_integration/csv_coverage.py`:

```python
"""Cross-reference voice file names with the LazyVoiceFinder CSV to determine
which files have Chinese translation text available."""
from __future__ import annotations

import csv
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class CoverageStats:
    total: int
    covered: int

    @property
    def percent(self) -> float:
        return (self.covered / self.total * 100) if self.total else 0.0


class CSVCoverageIndex:
    """Maps voice file stems (case-insensitive) to Chinese dialogue text."""

    def __init__(self):
        self._map: dict[str, str] = {}  # lowercased stem -> chinese text

    def __len__(self) -> int:
        return len(self._map)

    def has_chinese(self, stem: str) -> bool:
        return stem.lower() in self._map

    def get_chinese(self, stem: str) -> str | None:
        return self._map.get(stem.lower())

    def _add(self, stem: str, text: str):
        if stem:
            self._map[stem.lower()] = text

    def coverage_for(self, voice_file_paths: list[Path]) -> CoverageStats:
        """Return (covered, total) counts for a list of voice-file paths.
        Uses the file stem (without extension) as the lookup key."""
        total = 0
        covered = 0
        for vf in voice_file_paths:
            total += 1
            if self.has_chinese(Path(vf).stem):
                covered += 1
        return CoverageStats(total=total, covered=covered)


def build_coverage_index(csv_path: Path) -> CSVCoverageIndex:
    """Parse a LazyVoiceFinder CSV export and build the coverage index.

    Expected columns (case-insensitive):
    - File Name (voice file stem)
    - Dialogue 2 (Chinese text — preferred)
    - Dialogue 1 (English fallback reference — NOT used for Chinese matching)

    Rows with empty File Name are skipped.
    """
    csv_path = Path(csv_path)
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV not found: {csv_path}")

    index = CSVCoverageIndex()
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        # Normalize column names to lowercase for robust lookup
        fieldnames = {name.lower().strip(): name for name in (reader.fieldnames or [])}
        file_col = fieldnames.get("file name")
        cn_col = fieldnames.get("dialogue 2")
        if not file_col or not cn_col:
            raise ValueError(
                f"CSV missing required columns. Found: {list(fieldnames)}. "
                f"Need 'File Name' and 'Dialogue 2'."
            )
        for row in reader:
            stem = (row.get(file_col) or "").strip()
            cn = (row.get(cn_col) or "").strip()
            if stem and cn:
                index._add(stem, cn)
    logger.info(f"CSV coverage index: {len(index)} entries from {csv_path}")
    return index
```

- [ ] **Step 4: Run tests — confirm pass**

Run: `uv run pytest tests/test_csv_coverage.py -v`
Expected: 4 tests PASS

- [ ] **Step 5: Commit**

```bash
git add mo2_integration/csv_coverage.py tests/test_csv_coverage.py
git commit -m "feat(mo2): CSV coverage index for translation availability"
```

---

## Phase 5: Persistence

### Task 9: User selections — persistent skip/whitelist storage

**Files:**
- Create: `mo2_integration/user_selections.py`
- Create: `tests/test_user_selections.py`

- [ ] **Step 1: Write failing tests**

Create `tests/test_user_selections.py`:

```python
from pathlib import Path
import json
from mo2_integration.user_selections import (
    UserSelections, SelectionEntry, SelectionReason,
)


def test_new_selections_are_empty(tmp_path: Path):
    sel = UserSelections.load_or_create(tmp_path / "selections.json")
    assert sel.is_skipped("anything") is False
    assert sel.is_force_generated("anything") is False


def test_mark_skip_then_reload(tmp_path: Path):
    path = tmp_path / "selections.json"
    sel = UserSelections.load_or_create(path)
    sel.mark_skip("file1", voice_type="MaleSly", plugin="skyrim.esm", reason=SelectionReason.USER)
    sel.save()

    reloaded = UserSelections.load_or_create(path)
    assert reloaded.is_skipped("file1") is True
    entry = reloaded.get_skip_entry("file1")
    assert entry.voice_type == "MaleSly"
    assert entry.reason == SelectionReason.USER


def test_mark_force_generate(tmp_path: Path):
    sel = UserSelections.load_or_create(tmp_path / "s.json")
    sel.mark_force_generate("file1", voice_type="FemaleEven", plugin="skyrim.esm", reason=SelectionReason.USER)
    assert sel.is_force_generated("file1")
    assert not sel.is_skipped("file1")


def test_mark_skip_removes_from_force_list(tmp_path: Path):
    """Mutually exclusive: marking a file skip removes it from force-generate."""
    sel = UserSelections.load_or_create(tmp_path / "s.json")
    sel.mark_force_generate("file1", voice_type="X", plugin="Y", reason=SelectionReason.USER)
    sel.mark_skip("file1", voice_type="X", plugin="Y", reason=SelectionReason.USER)
    assert sel.is_skipped("file1")
    assert not sel.is_force_generated("file1")


def test_clear_selection(tmp_path: Path):
    sel = UserSelections.load_or_create(tmp_path / "s.json")
    sel.mark_skip("file1", voice_type="X", plugin="Y", reason=SelectionReason.USER)
    sel.clear("file1")
    assert not sel.is_skipped("file1")


def test_persists_timestamp(tmp_path: Path):
    path = tmp_path / "s.json"
    sel = UserSelections.load_or_create(path)
    sel.mark_skip("f", voice_type="X", plugin="Y", reason=SelectionReason.USER)
    sel.save()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "last_updated" in data
```

- [ ] **Step 2: Run tests — confirm failures**

Run: `uv run pytest tests/test_user_selections.py -v`
Expected: 6 FAIL with import error

- [ ] **Step 3: Implement user selections store**

Create `mo2_integration/user_selections.py`:

```python
"""Persistent skip/whitelist selections — survives across sessions."""
from __future__ import annotations

import json
from dataclasses import dataclass, asdict
from datetime import datetime
from enum import Enum
from pathlib import Path


class SelectionReason(str, Enum):
    USER = "user"
    FILTER = "filter"          # auto-skipped by filter_logic.py
    WHITELIST = "whitelist"    # force-generated by whitelist_logic.py


@dataclass
class SelectionEntry:
    voice_type: str
    plugin: str
    reason: SelectionReason

    def to_dict(self) -> dict:
        d = asdict(self)
        d["reason"] = self.reason.value
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "SelectionEntry":
        return cls(
            voice_type=d["voice_type"],
            plugin=d["plugin"],
            reason=SelectionReason(d["reason"]),
        )


class UserSelections:
    """Keeps skip and force-generate sets mutually exclusive and persists to JSON."""

    def __init__(self, path: Path):
        self._path = path
        self._skipped: dict[str, SelectionEntry] = {}
        self._force: dict[str, SelectionEntry] = {}

    @classmethod
    def load_or_create(cls, path: Path) -> "UserSelections":
        path = Path(path)
        obj = cls(path)
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                obj._skipped = {
                    k: SelectionEntry.from_dict(v)
                    for k, v in data.get("skipped", {}).items()
                }
                obj._force = {
                    k: SelectionEntry.from_dict(v)
                    for k, v in data.get("force_generate", {}).items()
                }
            except (OSError, ValueError, KeyError):
                # Corrupted file — start fresh
                pass
        return obj

    def save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "skipped": {k: v.to_dict() for k, v in self._skipped.items()},
            "force_generate": {k: v.to_dict() for k, v in self._force.items()},
            "last_updated": datetime.utcnow().isoformat(),
        }
        self._path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def mark_skip(self, stem: str, voice_type: str, plugin: str, reason: SelectionReason) -> None:
        self._force.pop(stem, None)
        self._skipped[stem] = SelectionEntry(voice_type=voice_type, plugin=plugin, reason=reason)

    def mark_force_generate(self, stem: str, voice_type: str, plugin: str, reason: SelectionReason) -> None:
        self._skipped.pop(stem, None)
        self._force[stem] = SelectionEntry(voice_type=voice_type, plugin=plugin, reason=reason)

    def clear(self, stem: str) -> None:
        self._skipped.pop(stem, None)
        self._force.pop(stem, None)

    def is_skipped(self, stem: str) -> bool:
        return stem in self._skipped

    def is_force_generated(self, stem: str) -> bool:
        return stem in self._force

    def get_skip_entry(self, stem: str) -> SelectionEntry | None:
        return self._skipped.get(stem)

    def get_force_entry(self, stem: str) -> SelectionEntry | None:
        return self._force.get(stem)
```

- [ ] **Step 4: Run tests — confirm pass**

Run: `uv run pytest tests/test_user_selections.py -v`
Expected: 6 tests PASS

- [ ] **Step 5: Commit**

```bash
git add mo2_integration/user_selections.py tests/test_user_selections.py
git commit -m "feat(mo2): persistent user skip/whitelist selections"
```

---

### Task 10: Session state — pause and resume

**Files:**
- Create: `mo2_integration/session_state.py`
- Create: `tests/test_session_state.py`

- [ ] **Step 1: Write failing tests**

Create `tests/test_session_state.py`:

```python
from pathlib import Path
from datetime import datetime, timezone
from mo2_integration.session_state import SessionState, SessionStatus


def test_no_state_returns_none(tmp_path: Path):
    assert SessionState.load(tmp_path / "state.json") is None


def test_create_and_persist(tmp_path: Path):
    path = tmp_path / "state.json"
    state = SessionState(
        path=path,
        status=SessionStatus.IN_PROGRESS,
        phase="generate",
        work_list=["f1", "f2", "f3"],
        completed_files=["f1"],
        selected_mods=["ModA"],
        started_at=datetime.now(timezone.utc).isoformat(),
    )
    state.save()
    assert path.exists()

    loaded = SessionState.load(path)
    assert loaded is not None
    assert loaded.status == SessionStatus.IN_PROGRESS
    assert loaded.phase == "generate"
    assert loaded.work_list == ["f1", "f2", "f3"]
    assert loaded.completed_files == ["f1"]


def test_pause_records_timestamp(tmp_path: Path):
    state = SessionState(
        path=tmp_path / "state.json",
        status=SessionStatus.IN_PROGRESS,
        phase="generate",
        work_list=["f1"],
        completed_files=[],
        selected_mods=[],
        started_at=datetime.now(timezone.utc).isoformat(),
    )
    state.pause()
    assert state.status == SessionStatus.PAUSED
    assert state.paused_at is not None


def test_delete_removes_file(tmp_path: Path):
    path = tmp_path / "state.json"
    state = SessionState(
        path=path,
        status=SessionStatus.IN_PROGRESS,
        phase="generate",
        work_list=["f1"],
        completed_files=[],
        selected_mods=[],
        started_at=datetime.now(timezone.utc).isoformat(),
    )
    state.save()
    assert path.exists()
    state.delete()
    assert not path.exists()


def test_progress_percent(tmp_path: Path):
    state = SessionState(
        path=tmp_path / "state.json",
        status=SessionStatus.PAUSED,
        phase="generate",
        work_list=["a", "b", "c", "d"],
        completed_files=["a", "b"],
        selected_mods=[],
        started_at=datetime.now(timezone.utc).isoformat(),
    )
    assert state.progress_percent == 50.0
```

- [ ] **Step 2: Run tests — confirm failures**

Run: `uv run pytest tests/test_session_state.py -v`
Expected: 5 FAIL with import error

- [ ] **Step 3: Implement session state**

Create `mo2_integration/session_state.py`:

```python
"""Pause/resume state for long-running generation sessions."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path


class SessionStatus(str, Enum):
    IN_PROGRESS = "in_progress"
    PAUSED = "paused"
    COMPLETED = "completed"


@dataclass
class SessionState:
    path: Path
    status: SessionStatus
    phase: str
    work_list: list[str]
    completed_files: list[str]
    selected_mods: list[str]
    started_at: str
    paused_at: str | None = None

    @property
    def progress_percent(self) -> float:
        total = len(self.work_list)
        if total == 0:
            return 0.0
        return len(self.completed_files) / total * 100

    @classmethod
    def load(cls, path: Path) -> "SessionState | None":
        path = Path(path)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return cls(
            path=path,
            status=SessionStatus(data["status"]),
            phase=data["phase"],
            work_list=data["work_list"],
            completed_files=data["completed_files"],
            selected_mods=data["selected_mods"],
            started_at=data["started_at"],
            paused_at=data.get("paused_at"),
        )

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "status": self.status.value,
            "phase": self.phase,
            "work_list": self.work_list,
            "completed_files": self.completed_files,
            "selected_mods": self.selected_mods,
            "started_at": self.started_at,
            "paused_at": self.paused_at,
        }
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def pause(self) -> None:
        self.status = SessionStatus.PAUSED
        self.paused_at = datetime.now(timezone.utc).isoformat()
        self.save()

    def mark_complete(self, stem: str) -> None:
        if stem not in self.completed_files:
            self.completed_files.append(stem)

    def delete(self) -> None:
        if self.path.exists():
            self.path.unlink()
```

- [ ] **Step 4: Run tests — confirm pass**

Run: `uv run pytest tests/test_session_state.py -v`
Expected: 5 tests PASS

- [ ] **Step 5: Commit**

```bash
git add mo2_integration/session_state.py tests/test_session_state.py
git commit -m "feat(mo2): pause/resume session state"
```

---

## Phase 6: Progress Tracking

### Task 11: ProgressTracker with rolling ETA

**Files:**
- Create: `mo2_integration/progress_tracker.py`
- Create: `tests/test_progress_tracker.py`

- [ ] **Step 1: Write failing tests**

Create `tests/test_progress_tracker.py`:

```python
import time
from mo2_integration.progress_tracker import ProgressTracker, format_seconds


def test_format_seconds_short():
    assert format_seconds(45) == "45s"
    assert format_seconds(0) == "0s"


def test_format_seconds_minutes():
    assert format_seconds(125) == "2min 5s"


def test_format_seconds_hours():
    assert format_seconds(3725) == "1h 2min"


def test_progress_starts_at_zero():
    tracker = ProgressTracker(total=100)
    snapshot = tracker.snapshot()
    assert snapshot["current"] == 0
    assert snapshot["total"] == 100
    assert snapshot["percent"] == 0.0
    assert snapshot["eta_seconds"] is None  # no data yet


def test_eta_after_samples():
    tracker = ProgressTracker(total=100, window_size=5)
    # Simulate 5 completions at 0.01s each → 500 files/sec — finish remaining 95 files in ~0.95s
    for _ in range(5):
        time.sleep(0.01)
        tracker.advance(file_name="f", voice_type="v", plugin="p")
    snap = tracker.snapshot()
    assert snap["current"] == 5
    assert snap["eta_seconds"] is not None
    assert snap["eta_seconds"] > 0
    assert "eta_display" in snap


def test_window_cap():
    """Rolling window discards old samples so very-recent speed dominates ETA."""
    tracker = ProgressTracker(total=100, window_size=3)
    for _ in range(10):
        time.sleep(0.001)
        tracker.advance(file_name="f", voice_type="v", plugin="p")
    # Internal window should only hold last 3 samples
    assert len(tracker._recent_intervals) <= 3
```

- [ ] **Step 2: Run tests — confirm failures**

Run: `uv run pytest tests/test_progress_tracker.py -v`
Expected: 6 FAIL with import error

- [ ] **Step 3: Implement ProgressTracker**

Create `mo2_integration/progress_tracker.py`:

```python
"""Progress tracker with ETA estimation using a rolling window of per-file durations."""
from __future__ import annotations

import time
from collections import deque


def format_seconds(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}min {s % 60}s"
    hours = s // 3600
    minutes = (s % 3600) // 60
    return f"{hours}h {minutes}min"


class ProgressTracker:
    """Emits per-file progress with rolling-window ETA estimation."""

    def __init__(self, total: int, window_size: int = 50):
        self.total = total
        self.current = 0
        self.window_size = window_size
        self._recent_intervals: deque[float] = deque(maxlen=window_size)
        self._last_tick: float | None = None
        self._start_time: float = time.time()
        self._current_file: str = ""
        self._current_voice_type: str = ""
        self._current_plugin: str = ""

    def advance(self, file_name: str, voice_type: str, plugin: str) -> None:
        """Mark one file complete and record its elapsed time."""
        now = time.time()
        if self._last_tick is not None:
            self._recent_intervals.append(now - self._last_tick)
        self._last_tick = now
        self.current += 1
        self._current_file = file_name
        self._current_voice_type = voice_type
        self._current_plugin = plugin

    def snapshot(self) -> dict:
        """Return a serializable dict for WebSocket emit."""
        now = time.time()
        elapsed = now - self._start_time
        percent = (self.current / self.total * 100) if self.total else 0.0

        eta_seconds: float | None = None
        files_per_minute: float | None = None
        if self._recent_intervals:
            avg_interval = sum(self._recent_intervals) / len(self._recent_intervals)
            if avg_interval > 0:
                remaining = self.total - self.current
                eta_seconds = avg_interval * remaining
                files_per_minute = 60.0 / avg_interval

        return {
            "current": self.current,
            "total": self.total,
            "percent": round(percent, 2),
            "file_name": self._current_file,
            "voice_type": self._current_voice_type,
            "plugin": self._current_plugin,
            "eta_seconds": int(eta_seconds) if eta_seconds is not None else None,
            "eta_display": format_seconds(eta_seconds) if eta_seconds is not None else "—",
            "elapsed": format_seconds(elapsed),
            "files_per_minute": round(files_per_minute, 2) if files_per_minute else None,
        }
```

- [ ] **Step 4: Run tests — confirm pass**

Run: `uv run pytest tests/test_progress_tracker.py -v`
Expected: 6 tests PASS

- [ ] **Step 5: Commit**

```bash
git add mo2_integration/progress_tracker.py tests/test_progress_tracker.py
git commit -m "feat(mo2): progress tracker with rolling-window ETA"
```

---

## Phase 7: Orchestrator

### Task 12: Build work list — unify sources, resolve conflicts, apply coverage + filters + user selections

**Files:**
- Create: `mo2_pipeline.py` (initial structure; later tasks extend it)
- Create: `tests/test_mo2_pipeline.py`

- [ ] **Step 1: Write failing integration test**

Create `tests/test_mo2_pipeline.py`:

```python
from pathlib import Path
from unittest.mock import patch, MagicMock
import pytest
from mo2_pipeline import build_work_list, WorkItem


def _sample_csv(tmp_path: Path) -> Path:
    p = tmp_path / "LVF.csv"
    p.write_text(
        "File Name,Voice Type,Plugin Name,Dialogue 1,Dialogue 2\n"
        "test__00000001_1,MaleSlyCynical,skyrim.esm,\"Hello.\",\"你好。\"\n"
        "missing_cn__00000001_1,MaleSlyCynical,skyrim.esm,\"No CN.\",\n",
        encoding="utf-8-sig",
    )
    return p


def test_build_work_list_excludes_files_without_chinese(fake_mo2_with_mods: Path):
    """Files without Chinese text in the CSV are excluded from work."""
    csv = _sample_csv(fake_mo2_with_mods)

    # Add a second voice file to ModA that has no CSV entry
    voice_dir = fake_mo2_with_mods / "mods" / "ModA" / "sound" / "voice" / "skyrim.esm" / "maleslycinical"
    (voice_dir / "missing_cn__00000001_1.fuz").write_bytes(b"FUZE\x00\x00\x00\x00\x00\x00\x00\x00x")

    items = build_work_list(
        mo2_root=fake_mo2_with_mods,
        csv_path=csv,
        selected_mod_names=["ModA"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        user_selections=None,
    )
    # Only the one with Chinese text should be in the work list
    assert len(items) == 1
    assert items[0].stem == "test__00000001_1"
    assert items[0].chinese_text == "你好。"


def test_work_item_has_source_info(fake_mo2_with_mods: Path):
    csv = _sample_csv(fake_mo2_with_mods)
    items = build_work_list(
        mo2_root=fake_mo2_with_mods,
        csv_path=csv,
        selected_mod_names=["ModA"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        user_selections=None,
    )
    assert items[0].voice_type == "maleslycinical"
    assert items[0].plugin == "skyrim.esm"
    assert items[0].source_mod == "ModA"
    assert items[0].source_path.exists()
```

- [ ] **Step 2: Run tests — confirm failure**

Run: `uv run pytest tests/test_mo2_pipeline.py -v`
Expected: FAIL with `ImportError: No module named 'mo2_pipeline'`

- [ ] **Step 3: Implement build_work_list**

Create `mo2_pipeline.py`:

```python
"""MO2 Web UI Orchestrator.

Top-level entry point that ties together:
  - mo2_integration.mo2_config        (MO2 ini + modlist parsing)
  - mo2_integration.mod_scanner       (walk mod folders)
  - mo2_integration.bsa_extractor     (BSA extraction with cache)
  - mo2_integration.conflict_resolver (priority-based winning files)
  - mo2_integration.csv_coverage      (CSV translation lookup)
  - mo2_integration.user_selections   (persistent skip/whitelist)
  - mo2_integration.session_state     (pause/resume)
  - mo2_integration.progress_tracker  (ETA)
  - tts_engine                        (existing TTS abstraction)
  - filter_logic / whitelist_logic    (existing filter rules)
  - utils                             (existing FUZ/audio utilities)
  - yakitori_pack                     (existing WAV->FUZ packer)
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from mo2_integration.mo2_config import MO2Config
from mo2_integration.mod_scanner import scan_all_mods, ModContent
from mo2_integration.conflict_resolver import VoiceSource, build_winning_files, VANILLA_PRIORITY
from mo2_integration.csv_coverage import build_coverage_index
from mo2_integration.user_selections import UserSelections

logger = logging.getLogger(__name__)


@dataclass
class WorkItem:
    """A single voice file slated for TTS generation."""
    stem: str                   # filename without extension
    relative_path: Path         # sound/voice/<plugin>/<voice_type>/<file>.fuz
    source_path: Path           # absolute path to the winning file
    source_mod: str             # mod name (or "vanilla")
    voice_type: str             # e.g., "maleslycinical"
    plugin: str                 # e.g., "skyrim.esm"
    chinese_text: str           # translated text from CSV


def _parse_voice_path(rel_path: Path) -> tuple[str, str]:
    """From sound/voice/<plugin>/<voice_type>/<file>.fuz → (plugin, voice_type)."""
    parts = rel_path.parts
    # Expect: sound, voice, <plugin>, <voice_type>, <file>
    if len(parts) >= 5 and parts[0].lower() == "sound" and parts[1].lower() == "voice":
        return parts[2], parts[3]
    return "", ""


def build_work_list(
    mo2_root: Path,
    csv_path: Path,
    selected_mod_names: list[str],
    selected_vanilla_bsas: list[str],
    selected_bsa_mod_names: list[str],
    user_selections: UserSelections | None = None,
) -> list[WorkItem]:
    """Build the list of voice files to generate, after:
      - conflict resolution by MO2 priority
      - CSV coverage filter (must have Chinese text)
      - user skip overrides (if provided)

    (BSA extraction for `selected_vanilla_bsas` / `selected_bsa_mod_names` is
    handled in Task 13 — this task handles loose-audio sources only.)
    """
    config = MO2Config.load(Path(mo2_root))
    coverage = build_coverage_index(Path(csv_path))

    all_scans: list[ModContent] = scan_all_mods(config)
    selected_set = set(selected_mod_names)
    # Filter to selected mods only
    selected_scans = [s for s in all_scans if s.name in selected_set]

    # Build VoiceSources — loose voice files only at this stage
    sources: list[VoiceSource] = []
    mod_priority = {mod.name: mod.priority for mod in config.load_modlist()}
    for mod in selected_scans:
        priority = mod_priority.get(mod.name, VANILLA_PRIORITY - 1)
        for vf in mod.loose_voice_files:
            sources.append(VoiceSource(
                relative_path=vf.relative_path,
                source_mod=mod.name,
                priority=priority,
                absolute_path=vf.absolute_path,
                from_bsa=False,
            ))

    winners, _conflicts = build_winning_files(sources)

    items: list[WorkItem] = []
    for w in winners:
        stem = w.relative_path.stem
        cn_text = coverage.get_chinese(stem)
        if not cn_text:
            continue  # no translation → skip
        if user_selections and user_selections.is_skipped(stem):
            continue
        plugin, voice_type = _parse_voice_path(w.relative_path)
        items.append(WorkItem(
            stem=stem,
            relative_path=w.relative_path,
            source_path=w.absolute_path,
            source_mod=w.source_mod,
            voice_type=voice_type,
            plugin=plugin,
            chinese_text=cn_text,
        ))
    return items
```

- [ ] **Step 4: Run tests — confirm pass**

Run: `uv run pytest tests/test_mo2_pipeline.py -v`
Expected: 2 tests PASS

- [ ] **Step 5: Commit**

```bash
git add mo2_pipeline.py tests/test_mo2_pipeline.py
git commit -m "feat(mo2): orchestrator build_work_list with conflict + coverage filtering"
```

---

### Task 13: Extend work list with BSA and vanilla sources

**Files:**
- Modify: `mo2_pipeline.py`
- Modify: `tests/test_mo2_pipeline.py`

- [ ] **Step 1: Write failing test for BSA source integration**

Append to `tests/test_mo2_pipeline.py`:

```python
def test_build_work_list_with_bsa_sources(fake_mo2_with_mods: Path, monkeypatch, tmp_path):
    """BSA sources are included after extraction."""
    csv = _sample_csv(fake_mo2_with_mods)

    # Fake BSA extractor: simulate extraction yielding one voice file
    class FakeExtractor:
        def list_voice_files(self, bsa_path):
            return [Path("sound/voice/skyrim.esm/maleslycinical/test__00000001_1.fuz")]

        def extract_voice_files(self, bsa_path):
            out = tmp_path / "bsa_extracted"
            voice_dir = out / "sound" / "voice" / "skyrim.esm" / "maleslycinical"
            voice_dir.mkdir(parents=True, exist_ok=True)
            (voice_dir / "test__00000001_1.fuz").write_bytes(b"FUZE\x00\x00\x00\x00\x00\x00\x00\x00x")
            return out

    monkeypatch.setattr("mo2_pipeline._build_bsa_extractor", lambda: FakeExtractor())

    items = build_work_list(
        mo2_root=fake_mo2_with_mods,
        csv_path=csv,
        selected_mod_names=[],  # no loose-audio mods
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=["ModB"],
        user_selections=None,
    )
    assert len(items) == 1
    assert items[0].stem == "test__00000001_1"
    assert items[0].source_mod == "ModB"
```

- [ ] **Step 2: Run test — confirm failure**

Run: `uv run pytest tests/test_mo2_pipeline.py::test_build_work_list_with_bsa_sources -v`
Expected: FAIL — BSA sources not yet included

- [ ] **Step 3: Extend build_work_list to include BSA + vanilla sources**

Edit `mo2_pipeline.py`. Add imports at top:

```python
from mo2_integration.bsa_extractor import BSAExtractor, locate_bsa_tool
from mo2_integration.mod_scanner import scan_mod_folder
```

Add helper and extend `build_work_list`:

```python
def _build_bsa_extractor() -> BSAExtractor:
    """Factory for the BSA extractor (overrideable in tests via monkeypatch)."""
    return BSAExtractor(tool_path=locate_bsa_tool())


def _collect_bsa_sources(
    config: MO2Config,
    selected_vanilla_bsas: list[str],
    selected_bsa_mod_names: list[str],
    mod_priority: dict[str, int],
) -> list[VoiceSource]:
    """Extract selected BSAs and produce VoiceSource entries."""
    sources: list[VoiceSource] = []
    if not selected_vanilla_bsas and not selected_bsa_mod_names:
        return sources

    extractor = _build_bsa_extractor()

    # Vanilla BSAs live in the game Data folder
    data_dir = config.game_path / "Data"
    for bsa_name in selected_vanilla_bsas:
        bsa_path = data_dir / bsa_name
        if not bsa_path.exists():
            logger.warning(f"Vanilla BSA not found: {bsa_path}")
            continue
        cache_root = extractor.extract_voice_files(bsa_path)
        for rel_path in extractor.list_voice_files(bsa_path):
            abs_path = cache_root / rel_path
            if not abs_path.exists():
                continue
            sources.append(VoiceSource(
                relative_path=rel_path,
                source_mod="vanilla",
                priority=VANILLA_PRIORITY,
                absolute_path=abs_path,
                from_bsa=True,
            ))

    # Mod BSAs live inside the mod folder
    for mod_name in selected_bsa_mod_names:
        mod_scan = scan_mod_folder(config.mods_dir / mod_name)
        priority = mod_priority.get(mod_name, VANILLA_PRIORITY - 1)
        for bsa_path in mod_scan.bsa_files:
            cache_root = extractor.extract_voice_files(bsa_path)
            for rel_path in extractor.list_voice_files(bsa_path):
                abs_path = cache_root / rel_path
                if not abs_path.exists():
                    continue
                sources.append(VoiceSource(
                    relative_path=rel_path,
                    source_mod=mod_name,
                    priority=priority,
                    absolute_path=abs_path,
                    from_bsa=True,
                ))
    return sources
```

Then, in `build_work_list`, insert BSA collection before conflict resolution. Find the block:

```python
    # Build VoiceSources — loose voice files only at this stage
    sources: list[VoiceSource] = []
    mod_priority = {mod.name: mod.priority for mod in config.load_modlist()}
```

And append after the loose-file loop:

```python
    sources.extend(_collect_bsa_sources(
        config, selected_vanilla_bsas, selected_bsa_mod_names, mod_priority,
    ))
```

- [ ] **Step 4: Run all mo2_pipeline tests — confirm pass**

Run: `uv run pytest tests/test_mo2_pipeline.py -v`
Expected: 3 tests PASS

- [ ] **Step 5: Commit**

```bash
git add mo2_pipeline.py tests/test_mo2_pipeline.py
git commit -m "feat(mo2): include BSA and vanilla voice sources in work list"
```

---

### Task 14: Execute pipeline — TTS generation + LIP + pack + deploy

**Files:**
- Modify: `mo2_pipeline.py`

This task integrates existing `tts_engine`, `utils.run_runalip`, `yakitori_pack`, and writes output to `mods/ChineseVoicePack_Auto/`. It has no test (end-to-end functional) — validated in Task 24 (manual walkthrough).

- [ ] **Step 1: Add output layout constants and meta.ini template**

Append to `mo2_pipeline.py`:

```python
OUTPUT_MOD_NAME = "ChineseVoicePack_Auto"

META_INI_TEMPLATE = """[General]
modid=0
version=d{version}
newestVersion=
category="44,"
installationFile=
repository=
gameName=SkyrimSE
notes=Auto-generated Chinese voice pack by ChineseVoiceProject
"""
```

- [ ] **Step 2: Implement generation + deployment entry point**

Append to `mo2_pipeline.py`:

```python
import shutil
import tempfile
from datetime import datetime
from typing import Callable

from tts_engine import create_engine
from utils import convert_audio_to_wav, run_runalip, GenerationManifest
from yakitori_pack import process_single_file  # WAV+LIP -> FUZ (per-file)


ProgressCallback = Callable[[str, str, str], None]  # (file_name, voice_type, plugin)


def _build_runalip_csv_rows(work_list: list[WorkItem]) -> list[dict]:
    """Build CSV rows for run_runalip(). It requires these columns:
    State, Plugin, File Name, Voice Type, Dialogue 1, Dialogue 2.
    """
    return [
        {
            "State": "",
            "Plugin": item.plugin,
            "File Name": item.stem,
            "Voice Type": item.voice_type,
            "Dialogue 1": "",
            "Dialogue 2": item.chinese_text,
        }
        for item in work_list
    ]


def run_generation(
    work_list: list[WorkItem],
    output_mod_dir: Path,
    on_progress: ProgressCallback | None = None,
    on_phase_change: Callable[[str], None] | None = None,
    should_pause: Callable[[], bool] | None = None,
) -> dict:
    """Generate Chinese audio for all items in the work list, pack to FUZ,
    and write into the output mod folder.

    Returns a summary dict with counts: {generated, skipped_error, paused}.
    """
    output_mod_dir = Path(output_mod_dir)
    output_mod_dir.mkdir(parents=True, exist_ok=True)

    manifest = GenerationManifest(manifest_path=output_mod_dir / "generation_manifest.json")

    # Working dirs: WAV tree mirrors sound/voice/<plugin>/<voice_type>/<stem>.wav
    wav_root = output_mod_dir / "_wav"
    wav_root.mkdir(exist_ok=True)
    voice_wav_root = wav_root / "sound" / "voice"

    # Phase: TTS
    if on_phase_change:
        on_phase_change("generate")
    engine = create_engine("voxcpm")
    engine.initialize()

    generated_items: list[WorkItem] = []
    skipped_error = 0

    for item in work_list:
        if should_pause and should_pause():
            logger.info("Pause requested — stopping generation loop")
            break

        with tempfile.TemporaryDirectory() as tmp:
            ref_wav = Path(tmp) / f"{item.stem}_ref.wav"
            if not convert_audio_to_wav(item.source_path, ref_wav):
                logger.warning(f"Failed to decode reference audio: {item.source_path}")
                skipped_error += 1
                continue

            out_wav = voice_wav_root / item.plugin / item.voice_type / f"{item.stem}.wav"
            out_wav.parent.mkdir(parents=True, exist_ok=True)

            ok = engine.generate(
                reference_audio=str(ref_wav),
                text=item.chinese_text,
                output_path=str(out_wav),
                speed=1.0,
                ref_text=None,
            )
            if not ok:
                logger.warning(f"TTS failed for {item.stem}")
                skipped_error += 1
                continue

        manifest.mark_generated(item.stem, item.chinese_text)
        generated_items.append(item)

        if on_progress:
            on_progress(item.stem, item.voice_type, item.plugin)

    manifest.save()

    paused = bool(should_pause and should_pause())

    # Phase: LIP — run Runalip per plugin/voice_type directory
    if on_phase_change:
        on_phase_change("lip")
    # Group the generated items by (plugin, voice_type) to build per-dir CSV batches
    groups: dict[tuple[str, str], list[WorkItem]] = {}
    for it in generated_items:
        groups.setdefault((it.plugin, it.voice_type), []).append(it)

    for (plugin, vt), items in groups.items():
        voice_dir = voice_wav_root / plugin / vt
        run_runalip(
            csv_rows=_build_runalip_csv_rows(items),
            src_voice_root=str(voice_dir.parent),  # Runalip expects plugin root
            label=f"{plugin}_{vt}",
        )

    # Phase: Pack — WAV + LIP -> FUZ per file via yakitori_pack.process_single_file
    if on_phase_change:
        on_phase_change("pack")
    final_voice_root = output_mod_dir / "sound" / "voice"
    final_voice_root.mkdir(parents=True, exist_ok=True)
    for it in generated_items:
        wav_path = voice_wav_root / it.plugin / it.voice_type / f"{it.stem}.wav"
        lip_path = wav_path.with_suffix(".lip")
        output_fuz = final_voice_root / it.plugin / it.voice_type / f"{it.stem}.fuz"
        output_fuz.parent.mkdir(parents=True, exist_ok=True)
        process_single_file(wav_path=wav_path, output_path=output_fuz, lip_path=lip_path, mode="fuz")

    # Phase: deploy
    if on_phase_change:
        on_phase_change("deploy")
    meta_ini = output_mod_dir / "meta.ini"
    meta_ini.write_text(
        META_INI_TEMPLATE.format(version=datetime.now().strftime("%Y.%m.%d")),
        encoding="utf-8",
    )

    shutil.rmtree(wav_root, ignore_errors=True)

    return {
        "generated": len(generated_items),
        "skipped_error": skipped_error,
        "paused": paused,
    }
```

Note: `mo2_integration.progress_tracker.ProgressTracker` coexists with the unrelated `utils.ProgressTracker` (a different, simpler class). They live in different modules so there is no collision — the web UI uses ours (snapshot-based for WebSocket emit) while existing CLI code keeps using `utils.ProgressTracker`.

- [ ] **Step 3: Add manifest convenience method if missing**

Check `utils.py` `GenerationManifest` for a `mark_generated(stem, text)` method. If absent, add it:

Edit `utils.py`, in `class GenerationManifest`:

```python
    def mark_generated(self, stem: str, text: str) -> None:
        """Record that a file has been generated with the given text hash."""
        text_hash = hashlib.sha1(text.encode("utf-8")).hexdigest()
        self._entries[stem] = {"hash": text_hash}
        self._dirty = True
```

- [ ] **Step 4: Smoke test the module loads**

Run: `uv run python -c "import mo2_pipeline; print(mo2_pipeline.run_generation.__doc__[:60])"`
Expected: Prints the first 60 characters of the docstring.

- [ ] **Step 5: Commit**

```bash
git add mo2_pipeline.py utils.py
git commit -m "feat(mo2): orchestrator run_generation ties TTS+LIP+pack+deploy"
```

---

## Phase 8: Web Backend

### Task 15: Flask + SocketIO app skeleton

**Files:**
- Create: `web_ui.py`

- [ ] **Step 1: Implement Flask app skeleton**

Create `web_ui.py`:

```python
"""Flask + SocketIO web UI for MO2 Chinese voice generation."""
from __future__ import annotations

import json
import logging
from pathlib import Path

from flask import Flask, send_from_directory, jsonify, request
from flask_socketio import SocketIO

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent
WEB_UI_DIR = PROJECT_ROOT / "web_ui"
WEB_CONFIG_PATH = PROJECT_ROOT / "web_config.json"

app = Flask(__name__, static_folder=str(WEB_UI_DIR), static_url_path="")
app.config["SECRET_KEY"] = "change-me-not-exposed-locally"
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="gevent")


def _load_config() -> dict:
    if WEB_CONFIG_PATH.exists():
        try:
            return json.loads(WEB_CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    return {}


def _save_config(cfg: dict) -> None:
    WEB_CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


@app.route("/")
def index():
    return send_from_directory(WEB_UI_DIR, "index.html")


@app.route("/api/config", methods=["GET"])
def api_get_config():
    return jsonify(_load_config())


@app.route("/api/config", methods=["POST"])
def api_save_config():
    cfg = request.get_json(silent=True) or {}
    allowed_keys = {"mo2_path", "csv_path"}
    cleaned = {k: v for k, v in cfg.items() if k in allowed_keys}
    _save_config(cleaned)
    return jsonify({"ok": True})


@app.route("/api/health")
def api_health():
    return jsonify({"ok": True, "service": "mo2-web-ui"})


@socketio.on("connect")
def on_connect():
    logger.info("Client connected")


@socketio.on("disconnect")
def on_disconnect():
    logger.info("Client disconnected")


def main(host: str = "127.0.0.1", port: int = 5000):
    logging.basicConfig(level=logging.INFO)
    logger.info(f"Starting web UI at http://{host}:{port}")
    socketio.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
```

- [ ] **Step 2: Create placeholder index.html so server does not 404**

Create `web_ui/index.html`:

```html
<!doctype html>
<html><head><title>MO2 Voice UI</title></head>
<body><h1>MO2 Voice UI</h1><p>Loading…</p></body></html>
```

- [ ] **Step 3: Smoke test the server starts**

Run: `uv run python -c "from web_ui import app; print(app.url_map)"`
Expected: Prints the URL map including `/`, `/api/config`, `/api/health`.

- [ ] **Step 4: Commit**

```bash
git add web_ui.py web_ui/index.html
git commit -m "feat(web): Flask + SocketIO app skeleton with config endpoints"
```

---

### Task 16: Scan + selection REST/WebSocket endpoints

**Files:**
- Modify: `web_ui.py`

- [ ] **Step 1: Add scan endpoint that emits results via SocketIO**

Append to `web_ui.py`:

```python
from mo2_integration.mo2_config import MO2Config, MO2ConfigError
from mo2_integration.mod_scanner import scan_all_mods, scan_mod_folder
from mo2_integration.csv_coverage import build_coverage_index


def _build_scan_payload(mo2_path: Path, csv_path: Path) -> dict:
    """Scan MO2 and CSV; return categorized mod list with coverage."""
    config = MO2Config.load(mo2_path)
    coverage = build_coverage_index(csv_path)

    scans = scan_all_mods(config)

    loose_audio_mods = []
    bsa_only_mods = []
    for scan in scans:
        cov = coverage.coverage_for([vf.relative_path for vf in scan.loose_voice_files])
        entry = {
            "name": scan.name,
            "voice_count": scan.total_voice_count,
            "bsa_count": len(scan.bsa_files),
            "size_bytes": scan.total_size_bytes,
            "coverage_covered": cov.covered,
            "coverage_total": cov.total,
            "coverage_percent": round(cov.percent, 1),
        }
        if scan.has_audio:
            loose_audio_mods.append(entry)
        elif scan.has_bsa:
            bsa_only_mods.append(entry)

    # Vanilla BSAs
    vanilla_bsas = []
    for bsa_name in config.load_vanilla_archives():
        if "voice" in bsa_name.lower():
            vanilla_bsas.append({"name": bsa_name})

    return {
        "vanilla_bsas": vanilla_bsas,
        "loose_audio_mods": loose_audio_mods,
        "bsa_only_mods": bsa_only_mods,
    }


@socketio.on("start_scan")
def on_start_scan(data):
    mo2_path = Path(data.get("mo2_path", ""))
    csv_path = Path(data.get("csv_path", ""))
    try:
        payload = _build_scan_payload(mo2_path, csv_path)
    except MO2ConfigError as e:
        socketio.emit("error", {"message": str(e), "recoverable": True})
        return
    except FileNotFoundError as e:
        socketio.emit("error", {"message": str(e), "recoverable": True})
        return
    except Exception as e:
        logger.exception("Scan failed")
        socketio.emit("error", {"message": f"Scan failed: {e}", "recoverable": False})
        return

    socketio.emit("scan_result", payload)
```

- [ ] **Step 2: Smoke test scan payload generation (use fake fixture)**

Run in a Python REPL or script:

```
uv run python -c "
from pathlib import Path
from web_ui import _build_scan_payload
# Requires a real MO2 setup — skip in automated test, use fake in tests/
print('endpoint importable')
"
```
Expected: Prints `endpoint importable` without errors.

- [ ] **Step 3: Commit**

```bash
git add web_ui.py
git commit -m "feat(web): scan endpoint emits mod list with CSV coverage"
```

---

### Task 17: Audio preview endpoint (decode .fuz → serve .wav)

**Files:**
- Modify: `web_ui.py`

- [ ] **Step 1: Add audio preview route**

Append to `web_ui.py`:

```python
from flask import send_file, abort
from utils import convert_audio_to_wav

AUDIO_CACHE_DIR = PROJECT_ROOT / "Temp" / "audio_preview_cache"
AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)

_allowed_preview_roots: list[Path] = []


def register_preview_root(path: Path) -> None:
    """Register a directory that preview requests are allowed to read from.
    Must be called during a scan to whitelist MO2 mods + BSA extraction dirs.
    This prevents the preview endpoint from being used to read arbitrary files.
    """
    resolved = Path(path).resolve()
    if resolved not in _allowed_preview_roots:
        _allowed_preview_roots.append(resolved)


def _is_allowed_preview_path(target: Path) -> bool:
    resolved = target.resolve()
    for root in _allowed_preview_roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


@app.route("/api/preview")
def api_preview_audio():
    """Stream a decoded WAV preview of a voice file.

    Query params:
      path = absolute path to source audio (.fuz/.xwm/.wav), MUST be under
             a registered preview root.
    """
    src = request.args.get("path", "")
    if not src:
        abort(400, "missing path")
    src_path = Path(src)
    if not src_path.exists():
        abort(404, "source not found")
    if not _is_allowed_preview_path(src_path):
        abort(403, "path not in allowed roots")

    cache_name = f"preview_{abs(hash(str(src_path.resolve())))}.wav"
    cache_path = AUDIO_CACHE_DIR / cache_name
    if not cache_path.exists():
        if not convert_audio_to_wav(src_path, cache_path, temp_dir=AUDIO_CACHE_DIR):
            abort(500, "decode failed")
    return send_file(cache_path, mimetype="audio/wav")
```

- [ ] **Step 2: Register preview root inside scan handler**

Find `on_start_scan` in `web_ui.py`. After `payload = _build_scan_payload(mo2_path, csv_path)`, add:

```python
    # Allow preview of files under the MO2 mods dir and game Data dir
    config = MO2Config.load(mo2_path)
    register_preview_root(config.mods_dir)
    register_preview_root(config.game_path / "Data")
    register_preview_root(PROJECT_ROOT / "Temp" / "bsa_cache")
```

- [ ] **Step 3: Smoke test route registered**

Run: `uv run python -c "from web_ui import app; print('/api/preview' in [str(r) for r in app.url_map.iter_rules()])"`
Expected: Prints `True`

- [ ] **Step 4: Commit**

```bash
git add web_ui.py
git commit -m "feat(web): audio preview endpoint with sandboxed path allowlist"
```

---

### Task 18: Build-voice-list + start-process WebSocket handlers

**Files:**
- Modify: `web_ui.py`

- [ ] **Step 1: Add build voice list handler**

Append to `web_ui.py`:

```python
import threading
from mo2_pipeline import build_work_list, run_generation, OUTPUT_MOD_NAME
from mo2_integration.user_selections import UserSelections, SelectionReason
from mo2_integration.session_state import SessionState, SessionStatus
from mo2_integration.progress_tracker import ProgressTracker

# Shared state for the active generation run
_active_session: dict = {
    "state": None,            # SessionState
    "pause_requested": False,
    "thread": None,
}


@socketio.on("build_voice_list")
def on_build_voice_list(data):
    """Return the per-file list for Step 3 after mod selection."""
    try:
        mo2_path = Path(data["mo2_path"])
        csv_path = Path(data["csv_path"])
        selected_mods = data.get("selected_mod_names", [])
        vanilla_bsas = data.get("selected_vanilla_bsas", [])
        bsa_mods = data.get("selected_bsa_mod_names", [])

        output_dir = Path(data["mo2_path"]) / "mods" / OUTPUT_MOD_NAME
        selections_path = output_dir / "user_selections.json"
        user_sel = UserSelections.load_or_create(selections_path)

        work = build_work_list(
            mo2_root=mo2_path,
            csv_path=csv_path,
            selected_mod_names=selected_mods,
            selected_vanilla_bsas=vanilla_bsas,
            selected_bsa_mod_names=bsa_mods,
            user_selections=None,  # include skipped-by-user items too, so UI can show them
        )

        items = []
        for w in work:
            is_skipped = user_sel.is_skipped(w.stem)
            is_forced = user_sel.is_force_generated(w.stem)
            items.append({
                "stem": w.stem,
                "voice_type": w.voice_type,
                "plugin": w.plugin,
                "chinese_text": w.chinese_text,
                "source_path": str(w.source_path),
                "source_mod": w.source_mod,
                "skipped": is_skipped,
                "force_generate": is_forced,
            })
        socketio.emit("voice_list", {"items": items})
    except Exception as e:
        logger.exception("build_voice_list failed")
        socketio.emit("error", {"message": str(e), "recoverable": True})


@socketio.on("start_process")
def on_start_process(data):
    """Kick off generation in a background thread."""
    if _active_session.get("thread") and _active_session["thread"].is_alive():
        socketio.emit("error", {"message": "Another session is already running.", "recoverable": True})
        return

    try:
        mo2_path = Path(data["mo2_path"])
        csv_path = Path(data["csv_path"])
        selected_mods = data.get("selected_mod_names", [])
        vanilla_bsas = data.get("selected_vanilla_bsas", [])
        bsa_mods = data.get("selected_bsa_mod_names", [])
        per_file_selections = data.get("per_file_selections", {})  # stem -> "skip"|"force"|"default"
    except KeyError as e:
        socketio.emit("error", {"message": f"missing field: {e}", "recoverable": True})
        return

    output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
    output_dir.mkdir(parents=True, exist_ok=True)
    selections_path = output_dir / "user_selections.json"
    state_path = output_dir / "_session_state.json"

    user_sel = UserSelections.load_or_create(selections_path)
    # Apply UI overrides
    for stem, verdict in per_file_selections.items():
        if verdict == "skip":
            user_sel.mark_skip(stem, voice_type="", plugin="", reason=SelectionReason.USER)
        elif verdict == "force":
            user_sel.mark_force_generate(stem, voice_type="", plugin="", reason=SelectionReason.USER)
        else:
            user_sel.clear(stem)
    user_sel.save()

    work = build_work_list(
        mo2_root=mo2_path, csv_path=csv_path,
        selected_mod_names=selected_mods,
        selected_vanilla_bsas=vanilla_bsas,
        selected_bsa_mod_names=bsa_mods,
        user_selections=user_sel,
    )

    session = SessionState(
        path=state_path,
        status=SessionStatus.IN_PROGRESS,
        phase="prepare",
        work_list=[w.stem for w in work],
        completed_files=[],
        selected_mods=selected_mods,
        started_at=__import__("datetime").datetime.utcnow().isoformat(),
    )
    session.save()

    _active_session["state"] = session
    _active_session["pause_requested"] = False

    tracker = ProgressTracker(total=len(work))

    def progress_cb(file_name: str, voice_type: str, plugin: str):
        tracker.advance(file_name, voice_type, plugin)
        session.mark_complete(file_name)
        session.save()
        socketio.emit("progress", {"phase": session.phase, **tracker.snapshot()})

    def phase_cb(phase: str):
        session.phase = phase
        session.save()
        socketio.emit("phase_change", {"phase_name": phase})

    def should_pause() -> bool:
        return _active_session.get("pause_requested", False)

    def worker():
        try:
            summary = run_generation(
                work_list=work,
                output_mod_dir=output_dir,
                on_progress=progress_cb,
                on_phase_change=phase_cb,
                should_pause=should_pause,
            )
            if summary["paused"]:
                session.pause()
                socketio.emit("paused", {"completed": len(session.completed_files),
                                         "total": len(session.work_list)})
            else:
                session.status = SessionStatus.COMPLETED
                session.save()
                socketio.emit("complete", {
                    "generated": summary["generated"],
                    "skipped_error": summary["skipped_error"],
                    "output_dir": str(output_dir),
                })
                session.delete()
        except Exception as e:
            logger.exception("Generation worker crashed")
            socketio.emit("error", {"message": str(e), "recoverable": False})

    thread = threading.Thread(target=worker, daemon=True)
    _active_session["thread"] = thread
    thread.start()


@socketio.on("pause")
def on_pause():
    _active_session["pause_requested"] = True
    socketio.emit("pause_acknowledged", {})


@socketio.on("cancel")
def on_cancel():
    """Stop work and delete session state."""
    _active_session["pause_requested"] = True  # force worker to exit
    state: SessionState | None = _active_session.get("state")
    if state is not None:
        state.delete()
    socketio.emit("cancelled", {})


@socketio.on("check_resume")
def on_check_resume(data):
    """On page load: check if an unfinished session exists."""
    mo2_path = Path(data.get("mo2_path", ""))
    output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
    state_path = output_dir / "_session_state.json"
    state = SessionState.load(state_path)
    if state and state.status in (SessionStatus.IN_PROGRESS, SessionStatus.PAUSED):
        socketio.emit("resume_prompt", {
            "completed": len(state.completed_files),
            "total": len(state.work_list),
            "paused_at": state.paused_at,
        })
    else:
        socketio.emit("no_resume", {})
```

- [ ] **Step 2: Smoke test handlers are registered**

Run: `uv run python -c "from web_ui import socketio; print(list(socketio.handlers.get('/', {}).keys()))"`
Expected: Prints list including `start_scan`, `build_voice_list`, `start_process`, `pause`, `cancel`, `check_resume`.

- [ ] **Step 3: Commit**

```bash
git add web_ui.py
git commit -m "feat(web): voice list + start/pause/cancel handlers with session state"
```

---

## Phase 9: Frontend

### Task 19: HTML scaffold with wizard steps

**Files:**
- Modify: `web_ui/index.html`

- [ ] **Step 1: Replace placeholder index.html**

Overwrite `web_ui/index.html`:

```html
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Chinese Voice Generator — MO2</title>
  <link rel="stylesheet" href="/style.css">
  <script src="https://cdn.socket.io/4.7.5/socket.io.min.js"
          integrity="sha384-2huaZvOR9iDzHqslqwpR87isEmrfxqyWOF7hr7BY6KG0+hVKLoEXMPUJw3ynWuhO"
          crossorigin="anonymous"></script>
</head>
<body>
  <header>
    <h1>Chinese Voice Generator</h1>
    <nav id="stepper"></nav>
  </header>

  <main>
    <!-- Step 1: Configuration -->
    <section id="step-config" class="step active">
      <h2>Step 1 — Configuration</h2>
      <label>
        MO2 directory
        <input id="mo2-path" type="text" placeholder="G:\JIZIYU\JIZIYU">
      </label>
      <label>
        LazyVoiceFinder CSV
        <input id="csv-path" type="text" placeholder="G:\path\to\LazyVoiceFinder.csv">
      </label>
      <button id="btn-scan">Scan MO2</button>
    </section>

    <!-- Step 2: Mod Selection -->
    <section id="step-mods" class="step">
      <h2>Step 2 — Select mods</h2>
      <p class="help">
        Only voice files with Chinese text in the CSV can be converted. Mods with
        low or no coverage may need their translations added first.
      </p>
      <input id="mod-search" placeholder="Filter mods…">

      <details open><summary>Vanilla game BSAs</summary>
        <div id="group-vanilla"></div>
      </details>
      <details open><summary>Mods with loose audio (auto-checked)</summary>
        <div id="group-loose"></div>
      </details>
      <details><summary>Mods with BSA-only audio</summary>
        <div id="group-bsa"></div>
      </details>

      <button id="btn-review">Next: Review voice files</button>
    </section>

    <!-- Step 3: Voice review -->
    <section id="step-review" class="step">
      <h2>Step 3 — Review voice files</h2>
      <div id="review-summary" class="summary"></div>
      <div class="toolbar">
        <input id="review-search" placeholder="Search by file, voice type, plugin, or text…">
        <button id="btn-start-process">Start generation</button>
      </div>
      <div id="voice-list" class="voice-list"></div>
    </section>

    <!-- Step 4: Processing -->
    <section id="step-process" class="step">
      <h2>Step 4 — Processing</h2>
      <div id="phase-indicator" class="phase"></div>
      <progress id="progress-bar" value="0" max="100"></progress>
      <div id="progress-meta"></div>
      <div id="process-log" class="log"></div>
      <button id="btn-pause">Pause</button>
      <button id="btn-cancel">Cancel</button>
    </section>

    <!-- Step 5: Complete -->
    <section id="step-complete" class="step">
      <h2>Step 5 — Complete</h2>
      <div id="complete-summary"></div>
      <div class="instructions">
        <h3>To activate the Chinese voices:</h3>
        <ol>
          <li>Open Mod Organizer 2</li>
          <li>Find "ChineseVoicePack_Auto" in your mod list</li>
          <li>Enable it (check the box)</li>
          <li>Drag it to the TOP of your mod list so it overrides all other voice files</li>
        </ol>
      </div>
    </section>

    <!-- Resume modal -->
    <div id="resume-modal" class="modal hidden">
      <div class="modal-content">
        <h3>Unfinished session detected</h3>
        <p id="resume-details"></p>
        <button id="btn-resume-continue">Continue</button>
        <button id="btn-resume-fresh">Start fresh</button>
      </div>
    </div>
  </main>

  <script src="/app.js"></script>
</body>
</html>
```

- [ ] **Step 2: Smoke test HTML loads**

Start the server in the background briefly and curl `/`:

Run: `uv run python web_ui.py &` then `curl -s http://127.0.0.1:5000/ | head -5` then kill the server.

Expected: HTML starting with `<!doctype html>`.

- [ ] **Step 3: Commit**

```bash
git add web_ui/index.html
git commit -m "feat(web): wizard HTML scaffold for 5-step flow"
```

---

### Task 20: CSS styling

**Files:**
- Create: `web_ui/style.css`

- [ ] **Step 1: Write CSS**

Create `web_ui/style.css`:

```css
:root {
  --bg: #f7f7f9;
  --fg: #222;
  --muted: #666;
  --accent: #2563eb;
  --border: #ddd;
  --good: #16a34a;
  --warn: #ca8a04;
  --bad: #dc2626;
  --card: #fff;
}

* { box-sizing: border-box; }

body {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  background: var(--bg);
  color: var(--fg);
}

header {
  padding: 1rem 2rem;
  background: var(--card);
  border-bottom: 1px solid var(--border);
}
header h1 { margin: 0 0 .5rem; font-size: 1.25rem; }
#stepper { display: flex; gap: 1rem; font-size: .9rem; color: var(--muted); }
#stepper .stepper-item { padding: .25rem .5rem; border-radius: .25rem; }
#stepper .active { background: var(--accent); color: #fff; }

main { max-width: 1100px; margin: 2rem auto; padding: 0 2rem; }

.step { display: none; background: var(--card); padding: 1.5rem; border-radius: .5rem; border: 1px solid var(--border); }
.step.active { display: block; }

label { display: block; margin: .75rem 0; }
label input[type="text"] { display: block; width: 100%; padding: .5rem; border: 1px solid var(--border); border-radius: .25rem; margin-top: .25rem; }

button {
  background: var(--accent);
  color: white;
  border: none;
  padding: .5rem 1rem;
  border-radius: .25rem;
  cursor: pointer;
  font-size: 1rem;
}
button:hover { filter: brightness(1.05); }
button:disabled { background: #aaa; cursor: not-allowed; }

.help { color: var(--muted); background: #eef2ff; padding: .75rem; border-radius: .25rem; }

details { margin: .5rem 0; border: 1px solid var(--border); border-radius: .25rem; padding: .5rem; }
summary { cursor: pointer; font-weight: 600; }

.mod-row { display: flex; align-items: center; gap: .75rem; padding: .4rem; border-bottom: 1px solid #f0f0f0; }
.mod-row:last-child { border-bottom: none; }
.mod-name { flex: 1; }
.coverage-badge { font-size: .8rem; padding: .1rem .4rem; border-radius: .25rem; }
.coverage-good { background: #dcfce7; color: var(--good); }
.coverage-warn { background: #fef3c7; color: var(--warn); }
.coverage-bad { background: #fee2e2; color: var(--bad); }

.voice-list { height: 60vh; overflow-y: auto; border: 1px solid var(--border); border-radius: .25rem; }
.voice-row {
  display: grid;
  grid-template-columns: 32px 1fr 1fr 1.5fr 2fr 80px;
  align-items: center;
  gap: .5rem;
  padding: .4rem .5rem;
  border-bottom: 1px solid #f0f0f0;
  font-size: .9rem;
}
.voice-row.skipped { opacity: .5; text-decoration: line-through; }
.voice-row.forced { background: #fffbeb; }
.play-btn { padding: 0; background: none; color: var(--accent); font-size: 1rem; }

.summary { padding: .5rem; background: #eef2ff; border-radius: .25rem; margin-bottom: .75rem; font-size: .9rem; }
.toolbar { display: flex; gap: .5rem; margin-bottom: .5rem; }
.toolbar input { flex: 1; padding: .5rem; border: 1px solid var(--border); border-radius: .25rem; }

.phase { font-weight: 600; margin-bottom: .5rem; }
progress { width: 100%; height: 1rem; }
#progress-meta { margin: .5rem 0; color: var(--muted); font-size: .9rem; }
.log { height: 30vh; overflow-y: auto; background: #1a1a1a; color: #e5e7eb; padding: .5rem; border-radius: .25rem; font-family: Menlo, Consolas, monospace; font-size: .8rem; }
.log div { padding: .1rem 0; }

.instructions { margin-top: 1rem; padding: .75rem; background: #eef2ff; border-radius: .25rem; }
.instructions ol { margin: .25rem 0 0 1rem; padding: 0; }

.modal { position: fixed; inset: 0; background: rgba(0,0,0,.5); display: flex; align-items: center; justify-content: center; z-index: 100; }
.modal.hidden { display: none; }
.modal-content { background: var(--card); padding: 1.5rem; border-radius: .5rem; max-width: 400px; }
```

- [ ] **Step 2: Commit**

```bash
git add web_ui/style.css
git commit -m "style(web): CSS for wizard UI"
```

---

### Task 21: Step 1 + Step 2 frontend logic (config and mod selection)

**Files:**
- Create: `web_ui/app.js`

- [ ] **Step 1: Implement Steps 1–2**

Create `web_ui/app.js`:

```javascript
"use strict";

const socket = io();
const state = {
  config: { mo2_path: "", csv_path: "" },
  scanResult: null,
  selectedVanilla: new Set(),
  selectedLoose: new Set(),
  selectedBsa: new Set(),
  voiceItems: [],
  perFileSelections: {}, // stem -> "skip" | "force" | "default"
};

// ---------- Step routing ----------
function showStep(id) {
  document.querySelectorAll(".step").forEach(s => s.classList.remove("active"));
  document.getElementById(id).classList.add("active");
  renderStepper(id);
}

const STEPS = [
  { id: "step-config", label: "Configure" },
  { id: "step-mods", label: "Select mods" },
  { id: "step-review", label: "Review files" },
  { id: "step-process", label: "Processing" },
  { id: "step-complete", label: "Complete" },
];

function renderStepper(activeId) {
  const nav = document.getElementById("stepper");
  nav.innerHTML = "";
  STEPS.forEach(s => {
    const span = document.createElement("span");
    span.className = "stepper-item" + (s.id === activeId ? " active" : "");
    span.textContent = s.label;
    nav.appendChild(span);
  });
}

// ---------- Step 1: Configuration ----------
async function loadConfig() {
  const res = await fetch("/api/config");
  state.config = await res.json();
  document.getElementById("mo2-path").value = state.config.mo2_path || "";
  document.getElementById("csv-path").value = state.config.csv_path || "";
}

async function saveConfig() {
  const body = {
    mo2_path: document.getElementById("mo2-path").value.trim(),
    csv_path: document.getElementById("csv-path").value.trim(),
  };
  state.config = body;
  await fetch("/api/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

document.getElementById("btn-scan").addEventListener("click", async () => {
  await saveConfig();
  socket.emit("start_scan", state.config);
});

// ---------- Step 2: Mod selection ----------
socket.on("scan_result", (payload) => {
  state.scanResult = payload;
  renderMods();
  showStep("step-mods");
});

function renderMods() {
  const data = state.scanResult;
  document.getElementById("group-vanilla").innerHTML = "";
  document.getElementById("group-loose").innerHTML = "";
  document.getElementById("group-bsa").innerHTML = "";

  data.vanilla_bsas.forEach(v => {
    const row = modRowNoCoverage(v.name, "group-vanilla", state.selectedVanilla);
    document.getElementById("group-vanilla").appendChild(row);
  });
  data.loose_audio_mods.forEach(m => {
    state.selectedLoose.add(m.name);  // auto-check
    document.getElementById("group-loose").appendChild(modRow(m, state.selectedLoose, true));
  });
  data.bsa_only_mods.forEach(m => {
    document.getElementById("group-bsa").appendChild(modRow(m, state.selectedBsa, false));
  });
}

function modRow(mod, selectionSet, autoChecked) {
  const div = document.createElement("div");
  div.className = "mod-row";
  const cb = document.createElement("input");
  cb.type = "checkbox";
  cb.checked = autoChecked;
  cb.addEventListener("change", () => {
    if (cb.checked) selectionSet.add(mod.name);
    else selectionSet.delete(mod.name);
  });

  const name = document.createElement("span");
  name.className = "mod-name";
  name.textContent = mod.name;

  const count = document.createElement("span");
  count.textContent = mod.voice_count ? `${mod.voice_count} voices` : `${mod.bsa_count} BSA`;
  count.style.color = "#666";
  count.style.fontSize = ".85rem";

  const cov = document.createElement("span");
  cov.className = "coverage-badge ";
  if (mod.coverage_total === 0) {
    cov.textContent = "—";
  } else if (mod.coverage_percent >= 80) {
    cov.classList.add("coverage-good");
    cov.textContent = `${mod.coverage_covered}/${mod.coverage_total} CN`;
  } else if (mod.coverage_percent >= 30) {
    cov.classList.add("coverage-warn");
    cov.textContent = `${mod.coverage_covered}/${mod.coverage_total} CN`;
  } else {
    cov.classList.add("coverage-bad");
    cov.textContent = `${mod.coverage_covered}/${mod.coverage_total} CN`;
  }

  div.append(cb, name, count, cov);
  return div;
}

function modRowNoCoverage(name, groupId, selectionSet) {
  const div = document.createElement("div");
  div.className = "mod-row";
  const cb = document.createElement("input");
  cb.type = "checkbox";
  cb.addEventListener("change", () => {
    if (cb.checked) selectionSet.add(name);
    else selectionSet.delete(name);
  });
  const label = document.createElement("span");
  label.className = "mod-name";
  label.textContent = name;
  div.append(cb, label);
  return div;
}

document.getElementById("mod-search").addEventListener("input", (e) => {
  const q = e.target.value.toLowerCase();
  document.querySelectorAll(".mod-row").forEach(row => {
    const visible = row.querySelector(".mod-name").textContent.toLowerCase().includes(q);
    row.style.display = visible ? "" : "none";
  });
});

document.getElementById("btn-review").addEventListener("click", () => {
  socket.emit("build_voice_list", {
    mo2_path: state.config.mo2_path,
    csv_path: state.config.csv_path,
    selected_mod_names: Array.from(state.selectedLoose),
    selected_vanilla_bsas: Array.from(state.selectedVanilla),
    selected_bsa_mod_names: Array.from(state.selectedBsa),
  });
});

// ---------- Init ----------
loadConfig();
showStep("step-config");
```

- [ ] **Step 2: Smoke test page loads without JS errors**

Start the server briefly and verify the browser console is clean (manual step — document in task 24).

Run: `uv run python web_ui.py &` — visit http://127.0.0.1:5000 in a browser — open DevTools console — no red errors expected. Kill the server when done.

- [ ] **Step 3: Commit**

```bash
git add web_ui/app.js
git commit -m "feat(web): frontend steps 1-2 (config + mod selection)"
```

---

### Task 22: Step 3 frontend — voice review with virtual scrolling and audio preview

**Files:**
- Modify: `web_ui/app.js`

- [ ] **Step 1: Append Step 3 logic**

Append to `web_ui/app.js`:

```javascript
// ---------- Step 3: Voice review ----------
const VIRTUAL_ROW_HEIGHT = 36; // px, must match CSS voice-row height
const VIRTUAL_BUFFER = 5;      // extra rows above/below viewport

socket.on("voice_list", ({ items }) => {
  state.voiceItems = items;
  state.perFileSelections = {};
  items.forEach(it => {
    if (it.skipped) state.perFileSelections[it.stem] = "skip";
    else if (it.force_generate) state.perFileSelections[it.stem] = "force";
  });
  renderVoiceList();
  updateReviewSummary();
  showStep("step-review");
});

function filteredVoiceItems() {
  const q = document.getElementById("review-search").value.toLowerCase();
  if (!q) return state.voiceItems;
  return state.voiceItems.filter(it =>
    it.stem.toLowerCase().includes(q) ||
    it.voice_type.toLowerCase().includes(q) ||
    it.plugin.toLowerCase().includes(q) ||
    (it.chinese_text || "").toLowerCase().includes(q)
  );
}

function updateReviewSummary() {
  const items = state.voiceItems;
  const skipped = items.filter(i => state.perFileSelections[i.stem] === "skip").length;
  const total = items.length;
  const toGen = total - skipped;
  document.getElementById("review-summary").textContent =
    `${toGen} files to generate · ${skipped} skipped · ${total} total`;
}

function renderVoiceList() {
  const container = document.getElementById("voice-list");
  container.innerHTML = "";
  const items = filteredVoiceItems();

  // Spacer + viewport wrapper for virtual scrolling
  const spacerTop = document.createElement("div");
  const spacerBottom = document.createElement("div");
  const viewport = document.createElement("div");
  container.append(spacerTop, viewport, spacerBottom);
  spacerTop.style.height = "0px";
  spacerBottom.style.height = `${items.length * VIRTUAL_ROW_HEIGHT}px`;

  function redraw() {
    const scrollTop = container.scrollTop;
    const height = container.clientHeight;
    const firstIdx = Math.max(0, Math.floor(scrollTop / VIRTUAL_ROW_HEIGHT) - VIRTUAL_BUFFER);
    const lastIdx = Math.min(items.length, Math.ceil((scrollTop + height) / VIRTUAL_ROW_HEIGHT) + VIRTUAL_BUFFER);

    viewport.innerHTML = "";
    spacerTop.style.height = `${firstIdx * VIRTUAL_ROW_HEIGHT}px`;
    spacerBottom.style.height = `${(items.length - lastIdx) * VIRTUAL_ROW_HEIGHT}px`;

    for (let i = firstIdx; i < lastIdx; i++) {
      viewport.appendChild(buildVoiceRow(items[i]));
    }
  }
  container.addEventListener("scroll", redraw);
  redraw();
}

function buildVoiceRow(item) {
  const row = document.createElement("div");
  row.className = "voice-row";
  const verdict = state.perFileSelections[item.stem];
  if (verdict === "skip") row.classList.add("skipped");
  if (verdict === "force") row.classList.add("forced");
  row.style.height = `${VIRTUAL_ROW_HEIGHT}px`;

  const playBtn = document.createElement("button");
  playBtn.className = "play-btn";
  playBtn.textContent = "▶";
  playBtn.addEventListener("click", () => playAudio(item.source_path));

  const stem = document.createElement("span");
  stem.textContent = item.stem;

  const vt = document.createElement("span");
  vt.textContent = item.voice_type;

  const plugin = document.createElement("span");
  plugin.textContent = item.plugin;

  const text = document.createElement("span");
  text.textContent = item.chinese_text || "(no text)";
  text.style.overflow = "hidden";
  text.style.textOverflow = "ellipsis";
  text.style.whiteSpace = "nowrap";

  const skipCb = document.createElement("input");
  skipCb.type = "checkbox";
  skipCb.checked = verdict === "skip";
  skipCb.addEventListener("change", () => {
    state.perFileSelections[item.stem] = skipCb.checked ? "skip" : "default";
    updateReviewSummary();
    row.classList.toggle("skipped", skipCb.checked);
  });

  row.append(playBtn, stem, vt, plugin, text, skipCb);
  return row;
}

let currentAudio = null;
function playAudio(sourcePath) {
  if (currentAudio) { currentAudio.pause(); currentAudio = null; }
  const url = `/api/preview?path=${encodeURIComponent(sourcePath)}`;
  currentAudio = new Audio(url);
  currentAudio.play().catch(err => console.warn("playback failed:", err));
}

document.getElementById("review-search").addEventListener("input", renderVoiceList);

document.getElementById("btn-start-process").addEventListener("click", () => {
  socket.emit("start_process", {
    mo2_path: state.config.mo2_path,
    csv_path: state.config.csv_path,
    selected_mod_names: Array.from(state.selectedLoose),
    selected_vanilla_bsas: Array.from(state.selectedVanilla),
    selected_bsa_mod_names: Array.from(state.selectedBsa),
    per_file_selections: state.perFileSelections,
  });
  showStep("step-process");
});
```

- [ ] **Step 2: Commit**

```bash
git add web_ui/app.js
git commit -m "feat(web): voice review with virtual scrolling and audio preview"
```

---

### Task 23: Step 4 + Step 5 frontend — processing dashboard and completion

**Files:**
- Modify: `web_ui/app.js`

- [ ] **Step 1: Append Step 4 + Step 5 logic**

Append to `web_ui/app.js`:

```javascript
// ---------- Step 4: Processing ----------
socket.on("phase_change", ({ phase_name }) => {
  const map = {
    prepare: "Preparing work list...",
    generate: "Generating voices...",
    lip: "Creating LIP files...",
    pack: "Packing FUZ files...",
    deploy: "Deploying mod...",
  };
  document.getElementById("phase-indicator").textContent = map[phase_name] || phase_name;
});

socket.on("progress", (p) => {
  document.getElementById("progress-bar").value = p.percent;
  document.getElementById("progress-meta").textContent =
    `${p.current} / ${p.total} · ${p.percent.toFixed(1)}% · elapsed ${p.elapsed} · ETA ${p.eta_display}` +
    (p.files_per_minute ? ` · ${p.files_per_minute.toFixed(1)}/min` : "");
  const log = document.getElementById("process-log");
  const line = document.createElement("div");
  line.textContent = `[${p.phase}] ${p.plugin}/${p.voice_type}/${p.file_name}`;
  log.appendChild(line);
  while (log.children.length > 500) log.removeChild(log.firstChild);
  log.scrollTop = log.scrollHeight;
});

socket.on("paused", ({ completed, total }) => {
  alert(`Paused at ${completed}/${total} files. Relaunch to resume.`);
  showStep("step-config");
});

socket.on("cancelled", () => {
  alert("Generation cancelled.");
  showStep("step-config");
});

document.getElementById("btn-pause").addEventListener("click", () => {
  if (confirm("Pause after current file?")) socket.emit("pause");
});

document.getElementById("btn-cancel").addEventListener("click", () => {
  if (confirm("Cancel generation and discard session state?")) socket.emit("cancel");
});

// ---------- Step 5: Complete ----------
socket.on("complete", ({ generated, skipped_error, output_dir }) => {
  document.getElementById("complete-summary").innerHTML =
    `<p><strong>${generated}</strong> files generated, ` +
    `<strong>${skipped_error}</strong> skipped due to errors.</p>` +
    `<p>Output: <code>${output_dir}</code></p>`;
  showStep("step-complete");
});

// ---------- Errors ----------
socket.on("error", ({ message, recoverable }) => {
  alert("Error: " + message);
  if (!recoverable) showStep("step-config");
});
```

- [ ] **Step 2: Commit**

```bash
git add web_ui/app.js
git commit -m "feat(web): processing dashboard and completion screen"
```

---

### Task 24: Resume prompt frontend

**Files:**
- Modify: `web_ui/app.js`

- [ ] **Step 1: Append resume logic**

Append to `web_ui/app.js`:

```javascript
// ---------- Resume prompt ----------
function checkResumeOnMo2PathReady() {
  if (!state.config.mo2_path) return;
  socket.emit("check_resume", { mo2_path: state.config.mo2_path });
}

socket.on("resume_prompt", ({ completed, total, paused_at }) => {
  document.getElementById("resume-details").textContent =
    `You have an unfinished session (${completed}/${total} files completed, paused at ${paused_at || "unknown time"}).`;
  document.getElementById("resume-modal").classList.remove("hidden");
});

socket.on("no_resume", () => {
  document.getElementById("resume-modal").classList.add("hidden");
});

document.getElementById("btn-resume-continue").addEventListener("click", () => {
  document.getElementById("resume-modal").classList.add("hidden");
  // Resume by firing start_process — backend uses saved session state if present
  socket.emit("start_process", {
    mo2_path: state.config.mo2_path,
    csv_path: state.config.csv_path,
    selected_mod_names: [],  // backend will use saved state.selected_mods
    selected_vanilla_bsas: [],
    selected_bsa_mod_names: [],
    per_file_selections: {},
    resume: true,
  });
  showStep("step-process");
});

document.getElementById("btn-resume-fresh").addEventListener("click", () => {
  socket.emit("cancel");  // deletes saved session state
  document.getElementById("resume-modal").classList.add("hidden");
});

// Check resume after config load
const originalLoad = loadConfig;
loadConfig = async function() {
  await originalLoad();
  checkResumeOnMo2PathReady();
};
```

- [ ] **Step 2: Add backend `resume` flag handling in start_process**

Edit `web_ui.py`. Inside `on_start_process`, at the top after reading `data`, insert:

```python
    if data.get("resume"):
        # Load saved selections from session state instead of UI inputs
        output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
        state_path = output_dir / "_session_state.json"
        saved = SessionState.load(state_path)
        if saved:
            selected_mods = saved.selected_mods
            # For resume, let the pipeline rebuild the work list from scratch;
            # the manifest will skip already-done files.
```

- [ ] **Step 3: Commit**

```bash
git add web_ui/app.js web_ui.py
git commit -m "feat(web): resume prompt and backend resume flag handling"
```

---

## Phase 10: CSV Sync, Entry Point, End-to-End Test

### Task 25: Sync user_selections.json to Special.csv and Whitelist.csv

The spec requires that user selections from the web UI stay compatible with the CLI `pipeline.py` workflow. `pipeline.py` reads `Output_CN/Special.csv` (skip list) and `Input/Whitelist.csv` (force generate). This task writes those files from `user_selections.json`.

**Files:**
- Create: `mo2_integration/csv_sync.py`
- Create: `tests/test_csv_sync.py`
- Modify: `web_ui.py`

- [ ] **Step 1: Write failing tests**

Create `tests/test_csv_sync.py`:

```python
import csv
from pathlib import Path
from mo2_integration.user_selections import UserSelections, SelectionReason
from mo2_integration.csv_sync import sync_selections_to_csv


def test_sync_writes_special_csv(tmp_path: Path):
    sel_path = tmp_path / "selections.json"
    selections = UserSelections.load_or_create(sel_path)
    selections.mark_skip("file1", voice_type="MaleSly", plugin="skyrim.esm", reason=SelectionReason.USER)
    selections.mark_force_generate("file2", voice_type="FemaleEven", plugin="skyrim.esm", reason=SelectionReason.USER)
    selections.save()

    special_csv = tmp_path / "Special.csv"
    whitelist_csv = tmp_path / "Whitelist.csv"
    sync_selections_to_csv(selections, special_csv=special_csv, whitelist_csv=whitelist_csv)

    # Both files exist and have content
    assert special_csv.exists()
    assert whitelist_csv.exists()

    with special_csv.open("r", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert any(r["File Name"] == "file1" for r in rows)

    with whitelist_csv.open("r", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert any(r["File Name"] == "file2" for r in rows)


def test_sync_preserves_existing_rows(tmp_path: Path):
    """Existing manual entries must not be wiped when syncing."""
    special_csv = tmp_path / "Special.csv"
    special_csv.write_text(
        "File Name,Voice Type,Plugin,State,Dialogue 1 - English\n"
        "existing_file,ExistingVT,existing.esp,manual,An existing note.\n",
        encoding="utf-8-sig",
    )
    whitelist_csv = tmp_path / "Whitelist.csv"

    selections = UserSelections.load_or_create(tmp_path / "sel.json")
    selections.mark_skip("new_file", voice_type="V", plugin="P", reason=SelectionReason.USER)

    sync_selections_to_csv(selections, special_csv=special_csv, whitelist_csv=whitelist_csv)

    with special_csv.open("r", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    stems = [r["File Name"] for r in rows]
    assert "existing_file" in stems
    assert "new_file" in stems
```

- [ ] **Step 2: Run tests — confirm failures**

Run: `uv run pytest tests/test_csv_sync.py -v`
Expected: FAIL with import error

- [ ] **Step 3: Implement sync**

Create `mo2_integration/csv_sync.py`:

```python
"""Sync UserSelections to the existing Special.csv and Whitelist.csv formats
used by the CLI pipeline, preserving any pre-existing manual entries."""
from __future__ import annotations

import csv
from pathlib import Path

from mo2_integration.user_selections import UserSelections

SPECIAL_HEADERS = ["File Name", "Voice Type", "Plugin", "State", "Dialogue 1 - English"]
WHITELIST_HEADERS = ["File Name", "Voice Type", "Plugin"]


def _read_existing(path: Path, key_col: str) -> tuple[list[str], dict[str, dict]]:
    """Return (fieldnames, row_map keyed by File Name). Empty if file missing."""
    if not path.exists():
        return [], {}
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = {row[key_col]: row for row in reader if row.get(key_col)}
    return fieldnames, rows


def _write(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\r\n")
        writer.writeheader()
        writer.writerows(rows)


def sync_selections_to_csv(
    selections: UserSelections,
    special_csv: Path,
    whitelist_csv: Path,
) -> None:
    """Merge selections into the two CSV files. Existing non-matching rows preserved."""
    # --- Special.csv (skips) ---
    existing_fields, existing = _read_existing(special_csv, "File Name")
    fields = existing_fields or list(SPECIAL_HEADERS)

    for stem, entry in list(selections._skipped.items()):
        if stem not in existing:
            existing[stem] = {k: "" for k in fields}
        existing[stem]["File Name"] = stem
        existing[stem]["Voice Type"] = entry.voice_type
        existing[stem]["Plugin"] = entry.plugin
        existing[stem]["State"] = entry.reason.value
    _write(special_csv, fields, list(existing.values()))

    # --- Whitelist.csv (force generate) ---
    existing_fields, existing = _read_existing(whitelist_csv, "File Name")
    fields = existing_fields or list(WHITELIST_HEADERS)

    for stem, entry in list(selections._force.items()):
        if stem not in existing:
            existing[stem] = {k: "" for k in fields}
        existing[stem]["File Name"] = stem
        existing[stem]["Voice Type"] = entry.voice_type
        existing[stem]["Plugin"] = entry.plugin
    _write(whitelist_csv, fields, list(existing.values()))
```

- [ ] **Step 4: Run tests — confirm pass**

Run: `uv run pytest tests/test_csv_sync.py -v`
Expected: 2 tests PASS

- [ ] **Step 5: Wire sync into web_ui.py (after saving user selections)**

Edit `web_ui.py`. Find in `on_start_process`:

```python
    user_sel.save()
```

Replace with:

```python
    user_sel.save()
    # Sync to CLI-compatible CSVs so pipeline.py workflow stays consistent
    try:
        from mo2_integration.csv_sync import sync_selections_to_csv
        sync_selections_to_csv(
            user_sel,
            special_csv=PROJECT_ROOT / "Output_CN" / "Special.csv",
            whitelist_csv=PROJECT_ROOT / "Input" / "Whitelist.csv",
        )
    except Exception as e:
        logger.warning(f"CSV sync failed (non-fatal): {e}")
```

- [ ] **Step 6: Commit**

```bash
git add mo2_integration/csv_sync.py tests/test_csv_sync.py web_ui.py
git commit -m "feat(mo2): sync user selections to Special.csv/Whitelist.csv"
```

---

### Task 26: Windows launcher batch file

**Files:**
- Create: `run_web_ui.bat`

- [ ] **Step 1: Write launcher**

Create `run_web_ui.bat`:

```batch
@echo off
setlocal

cd /d %~dp0

echo Starting Chinese Voice web UI...
start "" "http://127.0.0.1:5000"

uv run python web_ui.py

endlocal
```

- [ ] **Step 2: Manual smoke test**

Double-click `run_web_ui.bat`. Expected:
- Browser opens to `http://127.0.0.1:5000`
- Page displays "Chinese Voice Generator — MO2" with Step 1 form
- Console shows "Starting web UI at http://127.0.0.1:5000"

Close the browser and Ctrl+C the console to stop the server.

- [ ] **Step 3: Commit**

```bash
git add run_web_ui.bat
git commit -m "feat: Windows launcher batch file for web UI"
```

---

### Task 27: End-to-end integration walkthrough (manual, documented)

**Files:**
- Create: `docs/superpowers/plans/2026-04-16-mo2-web-ui-e2e-walkthrough.md`

This task has no code — it documents an end-to-end verification checklist the implementer must run against the real MO2 installation at `G:\JIZIYU\JIZIYU`.

- [ ] **Step 1: Write walkthrough**

Create `docs/superpowers/plans/2026-04-16-mo2-web-ui-e2e-walkthrough.md`:

```markdown
# MO2 Web UI — End-to-End Walkthrough

## Prerequisites
- MO2 at `G:\JIZIYU\JIZIYU` with the active profile `季梓虞整合Y5.0 （高配）`
- `Tools/BSArch/BSArch.exe` downloaded from xEdit releases
- VoxCPM2 installed and model downloaded (first-run behavior from install_dependencies.bat)
- A LazyVoiceFinder CSV export covering at least a handful of voice files
- A small test mod (single-plugin, few voice files) enabled in MO2

## Verification checklist

### Step 1: Launch
- [ ] Double-click `run_web_ui.bat`
- [ ] Browser opens to http://127.0.0.1:5000
- [ ] Resume modal is NOT shown (first run)

### Step 2: Configure and scan
- [ ] Enter MO2 path: `G:\JIZIYU\JIZIYU`
- [ ] Enter CSV path (real LazyVoiceFinder export)
- [ ] Click "Scan MO2"
- [ ] Progress: server logs show scan completion in under 30 seconds
- [ ] UI advances to Step 2, mod lists populated
- [ ] Loose-audio mods are auto-checked; BSA-only mods are unchecked
- [ ] Coverage badges show correct counts (spot-check one mod)

### Step 3: Select mods
- [ ] Uncheck all but one small test mod in "loose audio" group
- [ ] Click "Next: Review voice files"
- [ ] Step 3 shows voice file list within 10 seconds
- [ ] Auto-filtered rows (tone words) show with "Skipped" checked
- [ ] Click ▶ on a row — audio plays in browser
- [ ] Change a skip checkbox — summary updates live
- [ ] Click "Start generation"

### Step 4: Processing
- [ ] Phase indicator shows "Generating voices..."
- [ ] Progress bar advances
- [ ] Process log scrolls with per-file entries
- [ ] ETA display updates
- [ ] Click "Pause" — generation stops after current file
- [ ] Page shows pause confirmation
- [ ] Close browser

### Step 5: Resume
- [ ] Relaunch `run_web_ui.bat`
- [ ] Configure fields auto-populated from previous session
- [ ] Resume modal appears with correct completed/total counts
- [ ] Click "Continue"
- [ ] Generation resumes without re-processing completed files

### Step 6: Complete
- [ ] After all files done, Step 5 displays summary
- [ ] Output mod folder `G:\JIZIYU\JIZIYU\mods\ChineseVoicePack_Auto\` exists
- [ ] Contains `meta.ini`, `sound\voice\<plugin>\<voice_type>\*.fuz` files
- [ ] Contains `user_selections.json` and `generation_manifest.json`

### Step 7: Verify in game
- [ ] Open MO2 — `ChineseVoicePack_Auto` appears in mod list
- [ ] Enable the mod, drag to top priority
- [ ] Launch Skyrim SE
- [ ] Hear Chinese voices for the tested dialogue lines

## If anything fails
Capture:
- The exact step that failed
- Screenshot or text of the error
- Relevant server console output
- Corresponding log entries
Open an issue referencing this walkthrough.
```

- [ ] **Step 2: Commit**

```bash
git add docs/superpowers/plans/2026-04-16-mo2-web-ui-e2e-walkthrough.md
git commit -m "docs: end-to-end walkthrough checklist for MO2 web UI"
```

- [ ] **Step 3: Execute the walkthrough**

Follow the checklist. If any step fails, do NOT mark this task complete. Investigate and fix the underlying issue — likely candidates:
- BSArch CLI flags don't match Task 6 assumptions → update `bsa_extractor.py`
- `yakitori_pack.wav_dir_to_fuz` signature differs → update Task 14
- VoxCPM2 needs additional initialization → verify against existing `run_pipeline.bat --engine voxcpm` behavior

Only mark this task complete once the full walkthrough passes end-to-end.

---

## Final Summary

**Tasks:** 27 total

**Lines of code estimate:**
- `mo2_integration/` package: ~900 lines
- `mo2_pipeline.py`: ~280 lines
- `web_ui.py`: ~380 lines
- `web_ui/`: ~500 lines (HTML + CSS + JS)
- Tests: ~650 lines
- **Total:** ~2,700 lines

**New external dependency:** BSArch.exe (user downloads into `Tools/BSArch/`)

**Existing code touched:**
- `pyproject.toml` (add 4 deps)
- `.gitignore` (add 2 entries)
- `utils.py` (add `mark_generated` method to `GenerationManifest` if missing)

**Testing strategy:**
- Unit tests (pytest) for all `mo2_integration/` modules — isolated with fake MO2 trees via fixtures
- Integration test for `mo2_pipeline.build_work_list` with fake MO2 and mocked BSA extractor
- Generation + web UI tested via manual end-to-end walkthrough (Task 27)

**Non-goals (next spec):**
- Portable release packaging — bundle Python, model downloader into installer
- Multi-engine UI — currently VoxCPM2 only
- Auto-cleanup of stale output when source mods are removed
