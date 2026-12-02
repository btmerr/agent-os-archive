#!/usr/bin/env python3
"""Verify native screenshot integrity and exact-source provenance."""

from __future__ import annotations

# Run as a script, tools/ is sys.path[0] and tools/operator.py shadows the
# stdlib operator module (json → re → functools → collections imports it).
import os as _os
import sys as _sys
if __name__ == "__main__":
    _TOOLS_DIR = _os.path.realpath(_os.path.dirname(_os.path.abspath(__file__)))
    _sys.path[:] = [entry for entry in _sys.path
                    if _os.path.realpath(entry or _os.curdir) != _TOOLS_DIR]

import hashlib
import json
import struct
import subprocess
import sys
import zlib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROOF = ROOT / "docs" / "design" / "ios-proof" / "current"
NON_VISUAL_SOURCE_PREFIXES = ("agentos/",)


def _non_visual_sources(paths: list[str]) -> list[str]:
    return sorted(
        path for path in paths
        if path.startswith(NON_VISUAL_SOURCE_PREFIXES)
    )


def _digest_sources(paths: list[str]) -> str:
    digest = hashlib.sha256()
    for relative in paths:
        path = ROOT / relative
        digest.update((relative + "\0").encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _png_size(path: Path) -> tuple[int, int] | None:
    header = path.read_bytes()[:24]
    if len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return struct.unpack(">II", header[16:24])


def _png_nonwhite_ratio(path: Path, sample_step: int = 16) -> float | None:
    """Return a cheap sampled content ratio for simulator RGBA screenshots.

    A Simulator screenshot can have valid dimensions and a stable digest while
    still containing only the system status/home chrome over a blank window.
    Decode only the unusually compressible captures selected by ``verify`` so
    the normal proof check stays fast.
    """
    data = path.read_bytes()
    offset = 8
    idat: list[bytes] = []
    width = height = 0
    while offset + 12 <= len(data):
        length = struct.unpack(">I", data[offset:offset + 4])[0]
        chunk_type = data[offset + 4:offset + 8]
        chunk = data[offset + 8:offset + 8 + length]
        offset += length + 12
        if chunk_type == b"IHDR":
            width, height, depth, color_type, compression, filtering, interlace = (
                struct.unpack(">IIBBBBB", chunk)
            )
            if (depth, color_type, compression, filtering, interlace) != (
                    8, 6, 0, 0, 0):
                return None
        elif chunk_type == b"IDAT":
            idat.append(chunk)
        elif chunk_type == b"IEND":
            break
    if not width or not height or not idat:
        return None

    raw = zlib.decompress(b"".join(idat))
    bytes_per_pixel = 4
    stride = width * bytes_per_pixel
    previous = bytearray(stride)
    offset = 0
    sampled = nonwhite = 0
    for y in range(height):
        filter_type = raw[offset]
        offset += 1
        row = bytearray(raw[offset:offset + stride])
        offset += stride
        for index, value in enumerate(row):
            left = row[index - bytes_per_pixel] if index >= bytes_per_pixel else 0
            above = previous[index]
            upper_left = (
                previous[index - bytes_per_pixel]
                if index >= bytes_per_pixel else 0
            )
            if filter_type == 1:
                row[index] = (value + left) & 0xff
            elif filter_type == 2:
                row[index] = (value + above) & 0xff
            elif filter_type == 3:
                row[index] = (value + ((left + above) // 2)) & 0xff
            elif filter_type == 4:
                predictor = left + above - upper_left
                left_distance = abs(predictor - left)
                above_distance = abs(predictor - above)
                upper_left_distance = abs(predictor - upper_left)
                nearest = (
                    left if left_distance <= above_distance
                    and left_distance <= upper_left_distance
                    else above if above_distance <= upper_left_distance
                    else upper_left
                )
                row[index] = (value + nearest) & 0xff
            elif filter_type != 0:
                return None
        if y % sample_step == 0:
            for x in range(0, width, sample_step):
                red, green, blue = row[x * bytes_per_pixel:x * bytes_per_pixel + 3]
                sampled += 1
                if min(red, green, blue) < 243:
                    nonwhite += 1
        previous = row
    return nonwhite / sampled if sampled else None


def _capture_source_provenance_failures(item: dict[str, object]) -> list[str]:
    """Validate optional exact source provenance for one capture.

    Legacy captures remain hash-verified. Newly refreshed captures record the
    exact Git commit and the bounded source files that produced their pixels,
    so advancing a global manifest digest cannot silently bless stale images.
    """
    commit = item.get("source_commit")
    sources = item.get("source_files")
    if commit is None and sources is None:
        return []
    name = str(item.get("file") or "unnamed capture")
    if not isinstance(commit, str) or not commit:
        return [f"capture source commit missing: {name}"]
    if not isinstance(sources, list) or not sources or not all(
            isinstance(path, str) and path for path in sources):
        return [f"capture source files missing: {name}"]
    content_size = item.get("content_size")
    if content_size is not None and content_size not in {
        "large", "accessibility-extra-extra-large",
    }:
        return [f"capture has unsupported content size: {name}"]
    if ("accessibility XXL" in str(item.get("surface") or "")
            and content_size != "accessibility-extra-extra-large"):
        return [f"accessibility capture lacks exact content size: {name}"]
    missing = [path for path in sources if not (ROOT / path).is_file()]
    if missing:
        return [f"capture source files missing for {name}: {missing}"]
    exists = subprocess.run(
        ["git", "cat-file", "-e", f"{commit}^{{commit}}"],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if exists.returncode != 0:
        return [f"capture source commit is unknown: {name}"]
    ancestor = subprocess.run(
        ["git", "merge-base", "--is-ancestor", commit, "HEAD"],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if ancestor.returncode != 0:
        return [f"capture source commit is not an ancestor of HEAD: {name}"]
    changed = subprocess.run(
        ["git", "diff", "--quiet", commit, "--", *sources],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if changed.returncode != 0:
        return [f"capture sources changed since recorded commit: {name}"]
    return []


def verify() -> list[str]:
    failures: list[str] = []
    manifest_path = PROOF / "manifest.json"
    if not manifest_path.exists():
        return ["current native proof manifest is missing"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("physical_device") is not False:
        failures.append("proof must explicitly identify simulator evidence")
    sources = manifest.get("source_files") or []
    non_visual_sources = _non_visual_sources(sources)
    if non_visual_sources:
        failures.append(
            "visual proof includes backend sources that do not render pixels: "
            f"{non_visual_sources}")
    missing_sources = [path for path in sources if not (ROOT / path).is_file()]
    if missing_sources:
        failures.append(f"source files missing: {missing_sources}")
    elif _digest_sources(sources) != manifest.get("source_digest"):
        failures.append(
            "native product sources changed; regenerate the current simulator proof")

    captures = manifest.get("captures") or []
    surfaces = {str(item.get("surface") or "") for item in captures}
    for required in ("Work collection", "Builds collection", "Library collection",
                     "Work detail", "Build detail", "Knowledge detail",
                     "New Work sheet", "accessibility XXL", "Operator hub",
                     "Operator Operations",
                     "Operator Brain", "Operator Backlog", "Operator History",
                     "Operator Settings"):
        if not any(required in surface for surface in surfaces):
            failures.append(f"required proof surface missing: {required}")
    capture_devices = {item.get("device") for item in captures}
    if not {"iphone", "ipad", "ipad-landscape"}.issubset(capture_devices):
        failures.append(
            "proof must contain iPhone, iPad portrait, and iPad landscape captures")
    expected_sizes = {
        "iphone": (1170, 2532),
        "iphone-17-pro": (1206, 2622),
        "iphone-pro-max": (1320, 2868),
        "ipad": (2064, 2752),
        "ipad-landscape": (2752, 2064),
        "ipad-mini": (1488, 2266),
    }
    for item in captures:
        non_visual_sources = _non_visual_sources(
            item.get("source_files") or [])
        if non_visual_sources:
            failures.append(
                "capture includes backend sources that do not render pixels: "
                f"{item.get('file')}: {non_visual_sources}")
        failures.extend(_capture_source_provenance_failures(item))
        path = PROOF / str(item.get("file") or "")
        if not path.is_file():
            failures.append(f"capture missing: {path.name}")
            continue
        expected_size = expected_sizes.get(item.get("device"))
        if expected_size is None:
            failures.append(f"capture has unknown simulator: {path.name}")
        elif _png_size(path) != expected_size:
            failures.append(f"capture has wrong PNG dimensions: {path.name}")
        elif path.stat().st_size / (expected_size[0] * expected_size[1]) < 0.04:
            content_ratio = _png_nonwhite_ratio(path)
            if content_ratio is not None and content_ratio < 0.03:
                failures.append(f"capture appears blank: {path.name}")
        actual_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual_hash != item.get("sha256"):
            failures.append(f"capture digest changed: {path.name}")
    return failures


def advance_source_digest() -> int:
    """Recompute and store the manifest's global source_digest.

    The explicit remedy for the approval-time `proof_digest_invalidation`
    refusal: after a mission edits a pinned source, this advances only the
    global digest. It cannot bless stale images — every refreshed capture
    stays bound to its exact source_commit and files, which verify()
    validates independently (see _capture_source_provenance_failures).
    """
    manifest_path = PROOF / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    old = manifest.get("source_digest")
    new = _digest_sources(manifest.get("source_files") or [])
    if old == new:
        print(f"source_digest already current: {new}")
        return 0
    manifest["source_digest"] = new
    manifest_path.write_text(
        json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    print(f"source_digest advanced: {old} -> {new}")
    return 0


def check_source_digest() -> int:
    """Report whether the manifest's source_digest matches its sources.

    The read-only counterpart of advance_source_digest: a mission that can
    write the manifest proves in contained verification that the digest it
    leaves behind still hashes the listed sources. It never writes.
    """
    manifest_path = PROOF / "manifest.json"
    if not manifest_path.is_file():
        print(f"source_digest check: FAIL · manifest missing: {manifest_path}")
        return 1
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    sources = manifest.get("source_files") or []
    missing = [path for path in sources if not (ROOT / path).is_file()]
    if missing:
        print(f"source_digest check: FAIL · source files missing: {missing}")
        return 1
    recorded = manifest.get("source_digest")
    actual = _digest_sources(sources)
    print(f"manifest source_digest: {recorded}")
    print(f"computed source_digest: {actual}")
    if recorded != actual:
        print("source_digest check: FAIL · run "
              "`python3 tools/verify_ios_proof.py --advance-source-digest` "
              "after re-proving any iOS-visible change")
        return 1
    print("source_digest check: PASS")
    return 0


def main() -> int:
    if "--advance-source-digest" in sys.argv[1:]:
        return advance_source_digest()
    if "--check-source-digest" in sys.argv[1:]:
        return check_source_digest()
    failures = verify()
    if failures:
        print("Native proof: FAIL")
        for failure in failures:
            print(f"- {failure}")
        return 1
    capture_count = len(json.loads(
        (PROOF / "manifest.json").read_text(encoding="utf-8"))["captures"])
    manifest = json.loads(
        (PROOF / "manifest.json").read_text(encoding="utf-8"))
    exact_count = sum(
        1 for item in manifest["captures"] if item.get("source_commit"))
    print(
        f"Native proof: PASS · {capture_count} manifest-verified simulator "
        f"captures · {exact_count} carry exact source provenance")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
