#!/usr/bin/env python3
"""Vendor Commit Mono into the iOS app bundle. Run-once provenance tool.

Downloads the two tag-pinned OTFs the design system uses (regular 400 +
bold 700 uprights; hierarchy never uses a second face or italics) from
the official repo (github.com/eigilnikolajsen/commit-mono; the font
software is OFL-1.1 per its own license.txt, vendored alongside — the
repo's MIT LICENSE covers its website code). Verifies sha256 against the
pins recorded below. The OTFs are COMMITTED — the app build never
touches the network. Prints each font's PostScript name (UIFont(name:)
needs the exact PS name; guessing it is the classic custom-font failure).
"""

from __future__ import annotations

import hashlib
import shutil
import struct
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
FONT_DIR = REPO_ROOT / "apps" / "ios" / "AgentOS" / "Resources" / "Fonts"

TAG = "v1.143"
BASE = f"https://raw.githubusercontent.com/eigilnikolajsen/commit-mono/{TAG}"

MANIFEST = {
    "tag": TAG,
    "files": [
        {
            "path": "CommitMonoV142-400Regular.otf",
            "url": f"{BASE}/src/fonts/fontlab/CommitMonoV142-400Regular.otf",
            "sha256": "0283fa3bbdb5cb2cb695946a60ea4aa2a0ceb872079304fe548188ab82ee58b2",
        },
        {
            "path": "CommitMonoV142-700Regular.otf",
            "url": f"{BASE}/src/fonts/fontlab/CommitMonoV142-700Regular.otf",
            "sha256": "3450c73e1119cd712d7968adb066394afe2fec6dfa4649cf613d889b10f0a3cc",
        },
        {
            "path": "LICENSE.txt",
            "url": f"{BASE}/src/txt/license.txt",
            "sha256": "2e2dc937707819086e7631d02e6183fbe52316a89da0a611d9b09d3be7d4bd72",
        },
    ],
}

# Back-compat aliases derived from the single manifest (no duplicate pins).
FONTS = {
    entry["path"]: (entry["url"], entry["sha256"])
    for entry in MANIFEST["files"]
    if entry["path"].endswith(".otf")
}
LICENSE_URL = next(
    entry["url"] for entry in MANIFEST["files"] if entry["path"] == "LICENSE.txt"
)


def _download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


def postscript_name(otf: bytes) -> str:
    """Parse nameID 6 from the sfnt name table (stdlib only)."""
    (num_tables,) = struct.unpack(">H", otf[4:6])
    name_offset = None
    for i in range(num_tables):
        rec = otf[12 + 16 * i : 28 + 16 * i]
        tag, _checksum, offset, _length = struct.unpack(">4sIII", rec)
        if tag == b"name":
            name_offset = offset
            break
    if name_offset is None:
        raise ValueError("no name table")
    _fmt, count, string_offset = struct.unpack(
        ">HHH", otf[name_offset : name_offset + 6]
    )
    storage = name_offset + string_offset
    fallback = None
    for i in range(count):
        rec = otf[name_offset + 6 + 12 * i : name_offset + 18 + 12 * i]
        platform, encoding, _lang, name_id, length, offset = struct.unpack(">6H", rec)
        if name_id != 6:
            continue
        data = otf[storage + offset : storage + offset + length]
        if platform == 3 and encoding == 1:
            return data.decode("utf-16-be")
        if platform == 1 and fallback is None:
            fallback = data.decode("latin-1")
    if fallback is None:
        raise ValueError("no PostScript name record")
    return fallback


def _is_font_path(path: str) -> bool:
    return path.lower().endswith(".otf")


def _expected_ps_name(path: str) -> str:
    return Path(path).stem


def _license_valid(blob: bytes) -> bool:
    try:
        text = blob.decode("utf-8")
    except Exception:
        return False
    return "SIL Open Font License" in text


def fetch_all(
    *,
    dest_dir: Path = FONT_DIR,
    downloader: Callable[[str], bytes] = _download,
    manifest: dict | None = None,
    staging_dir: Path | None = None,
) -> int:
    """Stage every manifest member, validate the full bundle, then publish.

    All files are staged to a temporary location first. Validation
    (sha256 per file, PostScript name per font, license text) runs on
    the staged bundle before any destination write. Destination bytes
    are only touched after 100% of the manifest validates. Staging
    storage is removed after both success and failure.
    """

    if manifest is None:
        manifest = MANIFEST

    temp_obj = None
    staging_path: Path
    temp_created = False

    if staging_dir is None:
        temp_obj = tempfile.TemporaryDirectory()
        staging_path = Path(temp_obj.name)
        temp_created = True
    else:
        staging_path = Path(staging_dir)
        staging_path.mkdir(parents=True, exist_ok=True)

    try:
        # Stage every member before any validation or publish.
        for entry in manifest["files"]:
            url = entry["url"]
            path = entry["path"]
            print(f"fetching {url}")
            blob = downloader(url)
            digest = hashlib.sha256(blob).hexdigest()
            print(f"  sha256 {digest} ({len(blob)} bytes)")
            target = staging_path / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob)

        # Validate complete staged bundle before any destination write.
        for entry in manifest["files"]:
            path = entry["path"]
            pin = entry["sha256"]
            staged_file = staging_path / path
            if not staged_file.exists():
                print(f"ERROR: staged file missing for {path}", file=sys.stderr)
                return 1
            blob = staged_file.read_bytes()
            digest = hashlib.sha256(blob).hexdigest()
            if digest != pin:
                print(
                    f"ERROR: sha256 mismatch for {path} (pinned {pin})",
                    file=sys.stderr,
                )
                return 1
            if _is_font_path(path):
                try:
                    ps_name = postscript_name(blob)
                except Exception as exc:
                    print(
                        f"ERROR: PostScript name parse failed for {path}: {exc}",
                        file=sys.stderr,
                    )
                    return 1
                expected = _expected_ps_name(path)
                if ps_name != expected:
                    print(
                        f"ERROR: PostScript name mismatch for {path}: "
                        f"got {ps_name!r} expected {expected!r}",
                        file=sys.stderr,
                    )
                    return 1
                print(f"  staged {path}: PostScript name = {ps_name!r}")
            else:
                if not _license_valid(blob):
                    print(
                        f"ERROR: license content check failed for {path}",
                        file=sys.stderr,
                    )
                    return 1

        # All validated — publish atomically.
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        for entry in manifest["files"]:
            path = entry["path"]
            blob = (staging_path / path).read_bytes()
            target = dest_dir / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob)
            if _is_font_path(path):
                ps_name = postscript_name(blob)
                print(f"  vendored {path}: PostScript name = {ps_name!r}")
            else:
                print(f"vendored {path} from {entry['url']}")
        return 0
    finally:
        if temp_created and temp_obj is not None:
            try:
                temp_obj.cleanup()
            except Exception:
                pass
        else:
            # Caller-provided staging_dir: remove it entirely.
            try:
                if staging_path.exists():
                    shutil.rmtree(staging_path)
            except Exception:
                pass


def main() -> int:
    return fetch_all(dest_dir=FONT_DIR, downloader=_download, manifest=MANIFEST)


if __name__ == "__main__":
    sys.exit(main())
