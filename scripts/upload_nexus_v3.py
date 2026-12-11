"""Official Nexus Mods v3 Multipart Upload & Version Publisher (pure Python stdlib).

Implements the exact protocol used by `Nexus-Mods/upload-action`:
  1. Resolve v3 global `mod.id` & `file.id` from game-scoped IDs if needed
  2. `POST /v3/uploads/multipart` -> presigned S3 part URLs + completion URL
  3. Concurrent S3 `PUT` chunk uploads with retry & ETag capture
  4. S3 XML `CompleteMultipartUpload` + `POST /v3/uploads/{id}/finalise`
  5. Poll `GET /v3/uploads/{id}` until `state == "available"`
  6. `POST /v3/mod-files/{v3_file_id}/versions` + `POST /v3/mods/{v3_mod_id}/changelogs`

Reads `NEXUS_API_KEY` from environment or Windows HKCU\\Environment without ever printing it.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API_BASE = "https://api.nexusmods.com/v3"
GAME_DOMAIN = "skyrimspecialedition"
USER_AGENT = "Nexus-Mods/upload-action"


def _load_api_key() -> str:
    key = os.environ.get("NEXUS_API_KEY")
    if not key and os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as reg_k:
                key = winreg.QueryValueEx(reg_k, "NEXUS_API_KEY")[0]
        except OSError:
            key = None
    if not key or not str(key).strip():
        raise SystemExit("ERROR: NEXUS_API_KEY is not set in user environment.")
    return str(key).strip()


def _v3_request(method: str, path: str, api_key: str, payload: dict | None = None) -> dict:
    url = f"{API_BASE}{path}"
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "apikey": api_key,
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_txt = exc.read().decode("utf-8", errors="replace")[:800]
        raise RuntimeError(f"Nexus v3 HTTP {exc.code} on {method} {path}: {err_txt}") from exc


def _upload_single_part(archive_path: Path, part_url: str, part_num: int, total_parts: int, part_size: int) -> tuple[int, str]:
    offset = (part_num - 1) * part_size
    with archive_path.open("rb") as fh:
        fh.seek(offset)
        chunk = fh.read(part_size)

    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(
                part_url,
                data=chunk,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(chunk)),
                },
                method="PUT",
            )
            with urllib.request.urlopen(req, timeout=180) as resp:
                etag = resp.headers.get("ETag")
                if not etag:
                    raise RuntimeError(f"Missing ETag on part {part_num}")
                clean_etag = etag.replace('"', "").strip()
                print(f"  [Part {part_num:02d}/{total_parts:02d}] {len(chunk)/(1024*1024):.2f} MiB uploaded (ETag={clean_etag[:12]}...)", flush=True)
                return part_num, clean_etag
        except Exception as exc:
            if attempt == 3:
                raise RuntimeError(f"Part {part_num} failed after 3 attempts: {exc}") from exc
            time.sleep(2.0 * attempt)
    raise AssertionError("unreachable")


def _complete_multipart_xml(complete_url: str, parts: list[tuple[int, str]]) -> None:
    parts_sorted = sorted(parts, key=lambda x: x[0])
    items = "\n".join(
        f"  <Part>\n    <PartNumber>{pnum}</PartNumber>\n    <ETag>{etag}</ETag>\n  </Part>"
        for pnum, etag in parts_sorted
    )
    xml_body = f"<CompleteMultipartUpload>\n{items}\n</CompleteMultipartUpload>".encode("utf-8")
    req = urllib.request.Request(
        complete_url,
        data=xml_body,
        headers={
            "Content-Type": "application/xml",
            "Content-Length": str(len(xml_body)),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        err_txt = exc.read().decode("utf-8", errors="replace")[:800]
        raise RuntimeError(f"S3 CompleteMultipartUpload HTTP {exc.code}: {err_txt}") from exc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Upload a release archive to Nexus Mods via official v3 API")
    ap.add_argument("--archive", required=True, help="Path to .7z or .zip archive")
    ap.add_argument("--game-mod-id", default="169033", help="Game-scoped Nexus Mod ID (e.g. 169033)")
    ap.add_argument("--v3-file-id", default="6217849", help="Global v3 mod-file chain ID (e.g. 6217849)")
    ap.add_argument("--version", required=True, help="Version string (e.g. 4.1.0)")
    ap.add_argument("--display-name", default="MandarinBorn-MainFile", help="Display name on Nexus Files tab")
    ap.add_argument("--description", default="", help="Short file description (<= 255 chars)")
    ap.add_argument("--category", choices=["main", "optional", "miscellaneous"], default="main")
    ap.add_argument("--archive-existing", action="store_true", help="Move previous version in chain to Old Files")
    ap.add_argument("--update-mod-version", action="store_true", help="Update overall mod page version")
    ap.add_argument("--changelog-file", default="", help="Optional UTF-8 text file for version changelog")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    archive_path = Path(args.archive).resolve()
    if not archive_path.is_file():
        raise SystemExit(f"Archive does not exist: {archive_path}")
    if len(args.description) > 255:
        raise SystemExit(f"--description exceeds 255 chars ({len(args.description)})")

    changelog_txt = ""
    if args.changelog_file:
        changelog_txt = Path(args.changelog_file).read_text(encoding="utf-8").strip()

    size_bytes = archive_path.stat().st_size
    print(f"Archive: {archive_path.name} ({size_bytes / (1024*1024):.2f} MiB)", flush=True)

    if args.dry_run:
        print(
            f"[DRY-RUN] Would upload {archive_path.name} -> mod={args.game_mod_id}, "
            f"v3_file_id={args.v3_file_id}, version={args.version}, "
            f"archive_existing={args.archive_existing}, update_mod_version={args.update_mod_version}",
            flush=True,
        )
        return 0

    key = _load_api_key()

    # Resolve global v3 mod ID from game_scoped_id
    mod_resp = _v3_request("GET", f"/games/{GAME_DOMAIN}/mods/{args.game_mod_id}", key)
    v3_mod_id = str(mod_resp["data"]["id"])
    print(f"[1/6] Verified Nexus Mod '{mod_resp['data']['name']}' (game_id={args.game_mod_id} -> v3_id={v3_mod_id})", flush=True)

    # Create multipart upload session
    init_resp = _v3_request(
        "POST",
        "/uploads/multipart",
        key,
        {"filename": archive_path.name, "size_bytes": str(size_bytes)},
    )
    up_data = init_resp["data"]
    upload_id = up_data["id"]
    part_urls: list[str] = up_data["part_presigned_urls"]
    part_size = int(up_data["part_size_bytes"])
    complete_url: str = up_data["complete_presigned_url"]
    print(f"[2/6] Initialized multipart upload {upload_id} ({len(part_urls)} chunks x {part_size/(1024*1024):.1f} MiB)", flush=True)

    # Upload chunks
    results: list[tuple[int, str]] = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = [
            pool.submit(_upload_single_part, archive_path, u, idx + 1, len(part_urls), part_size)
            for idx, u in enumerate(part_urls)
        ]
        for fut in as_completed(futs):
            results.append(fut.result())

    # Complete S3 multipart + finalise
    print("[3/6] Completing S3 multipart assembly & finalising upload...", flush=True)
    _complete_multipart_xml(complete_url, results)
    fin_resp = _v3_request("POST", f"/uploads/{upload_id}/finalise", key)
    print(f"  Finalise state: {fin_resp.get('data', {}).get('state')}", flush=True)

    # Poll until available
    print("[4/6] Waiting for Nexus Mods virus/archive scan ('available')...", flush=True)
    delay = 2.0
    for attempt in range(1, 61):
        st_resp = _v3_request("GET", f"/uploads/{upload_id}", key)
        state = st_resp.get("data", {}).get("state")
        print(f"  Poll {attempt}/60: state={state}", flush=True)
        if state == "available":
            break
        if state in ("failed", "rejected", "error"):
            raise RuntimeError(f"Nexus upload scan failed: {st_resp}")
        time.sleep(delay)
        delay = min(delay * 1.35, 15.0)
    else:
        raise RuntimeError(f"Timed out waiting for upload {upload_id} to become available")

    # Publish new file version
    print(f"[5/6] Attaching new version {args.version} to mod-file chain {args.v3_file_id}...", flush=True)
    ver_payload: dict = {
        "upload_id": upload_id,
        "name": args.display_name,
        "version": args.version,
        "file_category": args.category,
        "archive_existing_file": bool(args.archive_existing),
        "allow_mod_manager_download": True,
        "update_mod_version": bool(args.update_mod_version),
    }
    if args.description:
        ver_payload["description"] = args.description

    ver_resp = _v3_request("POST", f"/mod-files/{args.v3_file_id}/versions", key, ver_payload)
    ver_obj = ver_resp.get("data", {}).get("version", ver_resp.get("data", {}))
    print(f"  Published version ID: {ver_obj.get('id')} (game_scoped_id={ver_obj.get('game_scoped_id')})", flush=True)

    # Optional changelog entry
    if changelog_txt:
        print(f"[6/6] Posting changelog for v{args.version}...", flush=True)
        try:
            _v3_request("POST", f"/mods/{v3_mod_id}/changelogs", key, {"version": args.version, "changelog": changelog_txt})
            print("  Changelog posted!", flush=True)
        except Exception as exc:
            print(f"  [WARN] File version is live, but changelog endpoint returned: {exc}", flush=True)

    print(f"\nSUCCESS: https://www.nexusmods.com/{GAME_DOMAIN}/mods/{args.game_mod_id}?tab=files", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
