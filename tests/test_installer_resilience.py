"""End-to-end cmd.exe & static resilience tests for `install_dependencies.bat`
and `scripts/build_release.py`.

Covers the real user bug report from v4.0:
  1. Broken `indygreg/python-build-standalone` mirror returning 5.79 KiB HTML (`Invalid gzip header`)
     even when switching VPN nodes -> fixed via `astral-sh` + npmmirror + Cloudflare + GitHub direct cascade.
  2. Unnecessary online `cpython-3.11` download when local Python 3.11 or root `.venv` (3.10/3.11)
     is already available, plus explicit option `[3]` to skip standalone Python download.
  3. Cross-drive hardlink warning spam (`UV_LINK_MODE=copy`) and strict `--python ".venv\\Scripts\\python.exe"`
     isolation on every `uv pip` invocation so root `.venv` can never be polluted.
  4. `index-tts/README.md` & `uv.lock` presence in staged release packages.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from scripts.build_release import stage_release, verify_staged_tree

PROJECT_ROOT = Path(__file__).resolve().parent.parent
INSTALL_BAT = PROJECT_ROOT / "install_dependencies.bat"
VOXCPM_BAT = PROJECT_ROOT / "voxcpm" / "setup_env.bat"


def test_bat_files_strict_crlf_no_bom_and_no_stale_indygreg_mirror():
    for bat in (INSTALL_BAT, VOXCPM_BAT):
        raw = bat.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{bat.name} must not have UTF-8 BOM"
        assert b"\n" not in raw.replace(b"\r\n", b""), f"{bat.name} must use strict Windows CRLF"
        text = raw.decode("utf-8")
        assert "indygreg/python-build-standalone" not in text, (
            f"{bat.name} still references stale indygreg mirror URL"
        )
        assert 'set "UV_LINK_MODE=copy"' in text

    inst_txt = INSTALL_BAT.read_text(encoding="utf-8")
    for line in inst_txt.splitlines():
        stripped = line.strip()
        if "pip install" in stripped and "pip install uv" not in stripped and not stripped.startswith("::"):
            assert '--python ".venv\\Scripts\\python.exe"' in stripped, (
                f"Unbound uv pip install could fall back to root .venv: {stripped}"
            )


def _build_native_pe_shim(target_exe: Path, main_py_code: str) -> None:
    """Build a genuine Windows PE `.exe` launcher using the current venv's UVSC trampoline stub."""
    trampoline_src = next((PROJECT_ROOT / ".venv" / "Scripts").glob("pytest.exe"))
    raw = trampoline_src.read_bytes()
    assert raw[-4:] == b"UVSC", "Expected uv script trampoline in .venv/Scripts/pytest.exe"
    path_len = struct.unpack("<I", raw[-8:-4])[0]
    before_path = raw[: -8 - path_len]
    pk_idx = before_path.find(b"PK\x03\x04")
    stub = before_path[:pk_idx]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("__main__.py", main_py_code)

    real_py = str(Path(sys.executable).resolve()).encode("utf-8")
    trailer = real_py + struct.pack("<I", len(real_py)) + b"UVSC"
    target_exe.parent.mkdir(parents=True, exist_ok=True)
    target_exe.write_bytes(stub + buf.getvalue() + trailer)


def _setup_fake_uv_workspace(tmp_path: Path, scenario: str) -> tuple[Path, Path]:
    """Create a sandboxed workspace with spaces in its path and a real PE `Tools\\uv\\uv.exe` shim."""
    ws = tmp_path / "MadanrinBorn MainFile 4.0 Test"
    ws.mkdir(parents=True)
    shutil.copy2(INSTALL_BAT, ws / "install_dependencies.bat")
    (ws / "cosyvoice" / "CosyVoice").mkdir(parents=True)
    (ws / "cosyvoice" / "requirements.txt").write_text("soundfile>=0.12.1\n", encoding="utf-8")

    state_file = tmp_path / "uv_state.json"
    state_file.write_text(
        json.dumps({"scenario": scenario, "py311_installed": scenario == "local_311", "calls": []}),
        encoding="utf-8",
    )

    real_py = Path(sys.executable).resolve()
    shim_code = f"""from __future__ import annotations
import json, os, shutil, subprocess, sys
from pathlib import Path

STATE_PATH = Path(r"{state_file}")
REAL_PY = Path(r"{real_py}")

def main() -> int:
    args = sys.argv[1:]
    st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    mirror = os.environ.get("UV_PYTHON_INSTALL_MIRROR")
    st["calls"].append({{
        "args": args,
        "cwd": os.getcwd(),
        "mirror": mirror,
        "link_mode": os.environ.get("UV_LINK_MODE"),
        "py_dl": os.environ.get("UV_PYTHON_DOWNLOADS"),
    }})
    STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")

    if args == ["--version"]:
        print("uv 0.13.10-shim")
        return 0

    if len(args) >= 2 and args[0] == "python" and args[1] == "find":
        req = args[2]
        if req == "3.11":
            if st["py311_installed"]:
                print(str(REAL_PY))
                return 0
            return 1
        if ">=3.10" in req and st["scenario"] == "local_310_only":
            print(str(REAL_PY))
            return 0
        return 1

    if len(args) >= 2 and args[0] == "python" and args[1] == "install":
        if st["scenario"] == "vpn_needs_github_direct":
            if not mirror:
                st["py311_installed"] = True
                STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
                return 0
            sys.stderr.write("error: Failed to extract archive: Invalid gzip header\\n")
            return 2
        if st["scenario"] in ("all_mirrors_fail_use_root_venv", "local_310_only"):
            sys.stderr.write("error: Request failed: offline\\n")
            return 2
        return 0

    if len(args) >= 2 and args[0] == "python" and args[1] == "uninstall":
        return 0

    if args and args[0] == "sync":
        venv_py = Path.cwd() / ".venv" / "Scripts" / "python.exe"
        venv_py.parent.mkdir(parents=True, exist_ok=True)
        if not venv_py.exists():
            shutil.copy2(REAL_PY, venv_py)
        return 0

    if args and args[0] == "venv":
        target = Path(args[1]) if len(args) > 1 and not args[1].startswith("-") else Path(".venv")
        venv_py = (Path.cwd() / target) / "Scripts" / "python.exe"
        venv_py.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REAL_PY, venv_py)
        return 0

    if args and args[0] == "pip":
        if "--python" in args:
            idx = args.index("--python")
            py_target = Path.cwd() / args[idx + 1]
            if not py_target.exists():
                sys.stderr.write(f"missing target python: {{py_target}}\\n")
                return 1
        return 0

    if args and args[0] == "run":
        py_idx = args.index("python")
        sub = [str(REAL_PY)] + args[py_idx + 1:]
        return subprocess.run(sub).returncode

    return 0

raise SystemExit(main())
"""
    _build_native_pe_shim(ws / "Tools" / "uv" / "uv.exe", shim_code)
    return ws, state_file


def _run_installer(ws: Path, choices: list[str]) -> subprocess.CompletedProcess[str]:
    net_c, eng_c, dl_c = choices
    env = dict(os.environ)
    env["ICV_NET_CHOICE"] = net_c
    env["ICV_ENGINE_CHOICE"] = eng_c
    env["ICV_MODEL_DL"] = dl_c
    env["ICV_NO_PAUSE"] = "1"
    return subprocess.run(
        ["cmd.exe", "/d", "/c", "install_dependencies.bat"],
        cwd=str(ws),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows cmd.exe batch installer test")
def test_installer_reuses_local_python_311_with_zero_cpython_downloads(tmp_path):
    ws, state_file = _setup_fake_uv_workspace(tmp_path, "local_311")
    res = _run_installer(ws, ["1", "3", "n"])
    assert res.returncode == 0, res.stdout + "\n" + res.stderr

    st = json.loads(state_file.read_text(encoding="utf-8"))
    install_calls = [c for c in st["calls"] if c["args"][:2] == ["python", "install"]]
    assert install_calls == [], "Must never download cpython when local 3.11 already exists"
    assert all(c["link_mode"] == "copy" for c in st["calls"])
    assert (ws / "cosyvoice" / ".venv" / "Scripts" / "python.exe").is_file(), (
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}\nCALLS:\n{json.dumps(st['calls'], indent=2)}"
    )
    # Also verify VoxCPM2 model download (`Y`) preserves spaces in `--cache-dir` path!
    (ws / "download_models.py").write_text("import sys; raise SystemExit(0)\n", encoding="utf-8")
    res_vox = _run_installer(ws, ["1", "1", "Y"])
    assert res_vox.returncode == 0
    st_vox = json.loads(state_file.read_text(encoding="utf-8"))
    dl_calls = [c["args"] for c in st_vox["calls"] if "download_models.py" in c["args"]]
    assert len(dl_calls) == 1
    cache_arg_idx = dl_calls[0].index("--cache-dir") + 1
    assert dl_calls[0][cache_arg_idx].endswith("MadanrinBorn MainFile 4.0 Test\\voxcpm\\hf_cache")



@pytest.mark.skipif(sys.platform != "win32", reason="Windows cmd.exe batch installer test")
def test_installer_cascades_from_broken_mirrors_to_github_direct_for_vpn_user(tmp_path):
    """Exact reproduction of user bug: choosing [1] China mode while behind VPN makes
    domestic mirrors fail with Invalid gzip header; cascade must clear mirror and succeed on GitHub direct."""
    ws, state_file = _setup_fake_uv_workspace(tmp_path, "vpn_needs_github_direct")
    res = _run_installer(ws, ["1", "3", "n"])
    assert res.returncode == 0, res.stdout + "\n" + res.stderr

    st = json.loads(state_file.read_text(encoding="utf-8"))
    mirrors_tried = [c["mirror"] for c in st["calls"] if c["args"][:2] == ["python", "install"]]
    assert len(mirrors_tried) == 4
    assert "mirror.nju.edu.cn/github-release/astral-sh/python-build-standalone" in (mirrors_tried[0] or "")
    assert "npmmirror.com" in (mirrors_tried[1] or "")
    assert "python-standalone.org" in (mirrors_tried[2] or "")
    assert not mirrors_tried[3], "4th fallback must clear UV_PYTHON_INSTALL_MIRROR for direct GitHub"

    assert (ws / "cosyvoice" / ".venv" / "Scripts" / "python.exe").is_file()
    cfg = json.loads((ws / "web_config.json").read_text(encoding="utf-8"))
    assert cfg["installed_engines"] == ["cosyvoice3"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows cmd.exe batch installer test")
def test_installer_falls_back_to_existing_root_venv_when_all_cpython_downloads_fail(tmp_path):
    """Exact reproduction of user with existing Python 3.10.22 root `.venv` when all cpython downloads fail."""
    ws, state_file = _setup_fake_uv_workspace(tmp_path, "all_mirrors_fail_use_root_venv")
    root_py = ws / ".venv" / "Scripts" / "python.exe"
    root_py.parent.mkdir(parents=True)
    shutil.copy2(Path(sys.executable).resolve(), root_py)

    res = _run_installer(ws, ["1", "3", "n"])
    assert res.returncode == 0, res.stdout + "\n" + res.stderr
    assert (ws / "cosyvoice" / ".venv" / "Scripts" / "python.exe").is_file()

    # Also test explicit option [3] (skip online cpython download completely -> 0 python install calls!)
    ws2, state2 = _setup_fake_uv_workspace(tmp_path / "opt3", "local_310_only")
    res2 = _run_installer(ws2, ["3", "3", "n"])
    assert res2.returncode == 0, res2.stdout + "\n" + res2.stderr
    st2 = json.loads(state2.read_text(encoding="utf-8"))
    assert [c for c in st2["calls"] if c["args"][:2] == ["python", "install"]] == []
    assert (ws2 / "cosyvoice" / ".venv" / "Scripts" / "python.exe").is_file()


def test_release_staging_includes_indextts_readme_and_strict_crlf_bats(tmp_path):
    stage = tmp_path / "stage_check"
    stage_release(stage, target="netdisk")
    errors = verify_staged_tree(stage, require_binaries=False)
    assert errors == []
    assert (stage / "index-tts" / "README.md").is_file()
    assert (stage / "voxcpm" / "setup_env.bat").is_file()
    from scripts.build_release import RELEASE_VERSION
    guide = (stage / "百度网盘玩家必读说明.txt").read_text("utf-8-sig")
    assert RELEASE_VERSION in guide and "安装中文质检模型.bat" in guide
    assert (stage / "安装中文质检模型.bat").read_bytes() == (stage / "install_qa_model.bat").read_bytes()
    assert not (stage / ".agents/rules").exists()
    assert not (stage / "YakitoriAudioConverter/Temp").exists()
    assert not (stage / "YakitoriAudioConverter/YakitoriAudioConverter.ini").exists()
    assert not (stage / "Tools/Runalip/Runalip UI.ini").exists()
    assert (stage / "web_config.json").read_text().strip() == "{}"
    assert (stage / "web_ui/director.js").is_file()


def test_qa_download_and_offline_discovery(tmp_path, monkeypatch):
    import director_audio as audio
    import download_models as models

    monkeypatch.delenv("ICV_QA_MODEL", raising=False)
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    cache = models._default_cache("qa")
    model = cache / ("models--" + models.QA_REPO.replace("/", "--")) / "snapshots" / "rev"
    model.mkdir(parents=True)
    (model / "model.bin").write_bytes(b"stub")
    assert not models._is_present("qa", cache)
    def fake_download(*, repo_id, cache_dir, allow_patterns):
        assert repo_id == models.QA_REPO and Path(cache_dir) == tmp_path
        for filename in allow_patterns:
            (model / filename).write_bytes(b"stub")
        return str(model)
    monkeypatch.setattr(models, "snapshot_download", fake_download)
    models._download_qa(cache)
    assert models._is_present("qa", cache)
    assert audio.local_model() == model


@pytest.mark.parametrize("sub", ["", "hub"])
def test_download_cache_layouts(tmp_path, sub):
    import download_models as models

    rev = tmp_path / sub / "models--openbmb--VoxCPM2" / "snapshots" / "rev"
    rev.mkdir(parents=True)
    (rev / "model.safetensors").touch()
    assert not models._is_present("voxcpm", tmp_path)
    (rev / "model.safetensors").write_bytes(b"stub")
    assert not models._is_present("voxcpm", tmp_path)  # the other files never arrived
    for name in models.model_files.VOXCPM:
        (rev / name).write_bytes(b"stub")
    assert models._is_present("voxcpm", tmp_path)
