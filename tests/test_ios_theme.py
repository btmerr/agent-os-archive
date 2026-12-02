"""The iOS theme artifacts stay bound to the design authority.

Tokens.swift and the app icon are generated (tools/gen_ios_tokens.py,
tools/gen_ios_icon.py); these tests regenerate and diff, so drift from
docs/design/DESIGN_SYSTEM.md is a mechanical failure, not an opinion.
The generator reads three explicit machine-readable authority tables
(IOS-COLOR-TOKENS, IOS-GRID-TOKENS, IOS-TYPE-ROLES); IosAuthorityBindingTest
proves each governed class (color, typography-role, grid) is actually bound
into the committed Swift and that mutating any governed value in the authority
without regenerating fails mechanically.
The cmap test proves the vendored Commit Mono actually covers the
system's structural glyphs — a missing glyph would silently cascade to
another face at render time and break column alignment. The pin test
proves the committed fonts are byte-identical to the tag-pinned
upstream release recorded in tools/fetch_commit_mono.py.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import subprocess
import struct
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
IOS_ROOT = REPO_ROOT / "apps" / "ios" / "AgentOS"
FONT_DIR = IOS_ROOT / "Resources" / "Fonts"

# ├ └ │ ─ (structure) · ■ ● ✗ (state glyphs) · · (unknown-state glyph)
# · ▶ ▼ (mono disclosure affordance) · ‹ (back) · … (busy ellipsis)
REQUIRED_GLYPHS = "├└│─■●✗·▶▼‹…"


class NativeProofFreshnessTest(unittest.TestCase):
    def test_current_simulator_proof_is_source_bound(self):
        path = REPO_ROOT / "tools" / "verify_ios_proof.py"
        spec = importlib.util.spec_from_file_location("verify_ios_proof", path)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        self.assertEqual(module.verify(), [])

    def test_capture_source_provenance_detects_stale_pixels(self):
        path = REPO_ROOT / "tools" / "verify_ios_proof.py"
        spec = importlib.util.spec_from_file_location("verify_ios_proof", path)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(
                ["git", "config", "user.email", "proof@example.invalid"],
                cwd=root, check=True)
            subprocess.run(
                ["git", "config", "user.name", "Proof Test"],
                cwd=root, check=True)
            (root / "source.swift").write_text("current\n", encoding="utf-8")
            subprocess.run(["git", "add", "source.swift"], cwd=root, check=True)
            subprocess.run(
                ["git", "commit", "-qm", "source"], cwd=root, check=True)
            commit = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
            module.ROOT = root
            item = {
                "file": "work.png",
                "surface": "Work detail",
                "source_commit": commit,
                "source_files": ["source.swift"],
                "content_size": "large",
            }
            self.assertEqual(
                module._capture_source_provenance_failures(item), [])
            (root / "source.swift").write_text("changed\n", encoding="utf-8")
            self.assertEqual(
                module._capture_source_provenance_failures(item),
                ["capture sources changed since recorded commit: work.png"])

    def test_accessibility_capture_requires_exact_content_size(self):
        path = REPO_ROOT / "tools" / "verify_ios_proof.py"
        spec = importlib.util.spec_from_file_location("verify_ios_proof", path)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        item = {
            "file": "work-accessibility.png",
            "surface": "Work detail · accessibility XXL",
        }
        self.assertEqual(module._capture_source_provenance_failures(item), [])
        item.update({
            "source_commit": "missing",
            "source_files": ["source.swift"],
            "content_size": "large",
        })
        self.assertEqual(
            module._capture_source_provenance_failures(item),
            ["accessibility capture lacks exact content size: "
             "work-accessibility.png"])


class ProofSourceDigestCheckTest(unittest.TestCase):
    """--check-source-digest reports a stale digest and never writes."""

    def setUp(self):
        path = REPO_ROOT / "tools" / "verify_ios_proof.py"
        spec = importlib.util.spec_from_file_location("verify_ios_proof", path)
        self.module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(self.module)
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.module.ROOT = root
        self.module.PROOF = root / "docs" / "design" / "ios-proof" / "current"
        self.module.PROOF.mkdir(parents=True)
        (root / "source.swift").write_text("current\n", encoding="utf-8")
        self.manifest = self.module.PROOF / "manifest.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _write_manifest(self, digest):
        self.manifest.write_text(json.dumps({
            "source_files": ["source.swift"], "source_digest": digest,
        }), encoding="utf-8")
        return self.manifest.read_bytes()

    def _check(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return self.module.check_source_digest()

    def test_matching_digest_exits_zero_without_writing(self):
        before = self._write_manifest(
            self.module._digest_sources(["source.swift"]))
        self.assertEqual(self._check(), 0)
        self.assertEqual(self.manifest.read_bytes(), before)

    def test_mismatching_digest_exits_one_without_writing(self):
        before = self._write_manifest("0" * 64)
        self.assertEqual(self._check(), 1)
        self.assertEqual(self.manifest.read_bytes(), before)

    def test_missing_source_or_manifest_exits_one(self):
        before = self._write_manifest(
            self.module._digest_sources(["source.swift"]))
        (self.module.ROOT / "source.swift").unlink()
        self.assertEqual(self._check(), 1)
        self.assertEqual(self.manifest.read_bytes(), before)
        self.manifest.unlink()
        self.assertEqual(self._check(), 1)
        self.assertFalse(self.manifest.exists())


def _relative_luminance(value):
    channels = [int(value[index:index + 2], 16) / 255 for index in (0, 2, 4)]
    linear = [
        channel / 12.92 if channel <= 0.04045
        else ((channel + 0.055) / 1.055) ** 2.4
        for channel in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast_ratio(first, second):
    high, low = sorted(
        (_relative_luminance(first), _relative_luminance(second)), reverse=True
    )
    return (high + 0.05) / (low + 0.05)


def _load_tool(name):
    path = REPO_ROOT / "tools" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _cmap_glyph_id(otf, codepoint):
    """Resolve codepoint -> glyph id (0 = missing) via cmap format 12 or 4."""
    (num_tables,) = struct.unpack(">H", otf[4:6])
    cmap_offset = None
    for i in range(num_tables):
        tag, _cs, offset, _ln = struct.unpack(">4sIII", otf[12 + 16 * i : 28 + 16 * i])
        if tag == b"cmap":
            cmap_offset = offset
            break
    if cmap_offset is None:
        raise AssertionError("font has no cmap table")
    _version, count = struct.unpack(">HH", otf[cmap_offset : cmap_offset + 4])
    subtables = []
    for i in range(count):
        platform, encoding, offset = struct.unpack(
            ">HHI", otf[cmap_offset + 4 + 8 * i : cmap_offset + 12 + 8 * i]
        )
        subtables.append((platform, encoding, cmap_offset + offset))

    def rank(entry):
        platform, encoding, _ = entry
        if (platform, encoding) == (3, 10):
            return 0
        if (platform, encoding) == (3, 1):
            return 1
        return 2 if platform == 0 else 3

    for _platform, _encoding, offset in sorted(subtables, key=rank):
        (fmt,) = struct.unpack(">H", otf[offset : offset + 2])
        if fmt == 12:
            (n_groups,) = struct.unpack(">I", otf[offset + 12 : offset + 16])
            for g in range(n_groups):
                start, end, start_glyph = struct.unpack(
                    ">III", otf[offset + 16 + 12 * g : offset + 28 + 12 * g]
                )
                if start <= codepoint <= end:
                    return start_glyph + (codepoint - start)
            return 0
        if fmt == 4:
            (seg_x2,) = struct.unpack(">H", otf[offset + 6 : offset + 8])
            seg = seg_x2 // 2
            ends = struct.unpack(f">{seg}H", otf[offset + 14 : offset + 14 + seg_x2])
            starts_off = offset + 16 + seg_x2
            starts = struct.unpack(f">{seg}H", otf[starts_off : starts_off + seg_x2])
            deltas_off = starts_off + seg_x2
            deltas = struct.unpack(f">{seg}h", otf[deltas_off : deltas_off + seg_x2])
            ranges_off = deltas_off + seg_x2
            ranges = struct.unpack(f">{seg}H", otf[ranges_off : ranges_off + seg_x2])
            for i in range(seg):
                if starts[i] <= codepoint <= ends[i]:
                    if ranges[i] == 0:
                        return (codepoint + deltas[i]) & 0xFFFF
                    addr = ranges_off + 2 * i + ranges[i] + 2 * (codepoint - starts[i])
                    (gid,) = struct.unpack(">H", otf[addr : addr + 2])
                    return 0 if gid == 0 else (gid + deltas[i]) & 0xFFFF
            return 0
    raise AssertionError("no usable cmap subtable (format 4 or 12)")


class IosTokensTest(unittest.TestCase):
    def test_tokens_swift_matches_design_authority(self):
        gen = _load_tool("gen_ios_tokens")
        expected = gen.generate(
            (REPO_ROOT / "docs" / "design" / "DESIGN_SYSTEM.md").read_text("utf-8")
        )
        actual = (IOS_ROOT / "Theme" / "Tokens.swift").read_text("utf-8")
        self.assertEqual(
            expected, actual,
            "Tokens.swift is stale — regenerate: python3 tools/gen_ios_tokens.py",
        )

    def test_amber_is_a_single_reserved_slot(self):
        swift = (IOS_ROOT / "Theme" / "Tokens.swift").read_text("utf-8")
        self.assertEqual(
            swift.count("0xFFB454"), 1,
            "amber (dark #ffb454) must appear exactly once — it is reserved",
        )

    def test_dynamic_colors_preserve_appearance_during_contrast_changes(self):
        swift = (IOS_ROOT / "Theme" / "Tokens.swift").read_text("utf-8")
        self.assertIn("traits.userInterfaceStyle == .unspecified", swift)
        self.assertIn("UITraitCollection.current.userInterfaceStyle", swift)

    def test_native_text_tokens_meet_normal_text_contrast(self):
        gen = _load_tool("gen_ios_tokens")
        authority = (
            REPO_ROOT / "docs" / "design" / "DESIGN_SYSTEM.md"
        ).read_text("utf-8")
        colors = {
            slug: (dark, light) for slug, dark, light, _job in gen._colors(authority)
        }
        for foreground in ("ink", "ink-dim", "amber", "green", "red"):
            for theme_index, theme in enumerate(("dark", "light")):
                for background in ("bg", "surface"):
                    ratio = _contrast_ratio(
                        colors[foreground][theme_index],
                        colors[background][theme_index],
                    )
                    self.assertGreaterEqual(
                        ratio, 4.5,
                        f"{foreground} on {background} in {theme}: {ratio:.2f}:1",
                    )

    def test_dual_voice_type_roles_replace_one_face_rule(self):
        # The retired authority rule was "one monospace family everywhere";
        # the committed Swift must now carry the dual-voice contract.
        swift = (IOS_ROOT / "Theme" / "Tokens.swift").read_text("utf-8")
        self.assertIn("enum DSType", swift)
        self.assertIn("case proportional, mono", swift)
        self.assertIn('static let monoFamily = "CommitMono"', swift)
        self.assertIn("voice: .proportional", swift)
        self.assertIn("voice: .mono", swift)

    def test_mono_voice_has_a_real_monospace_fallback(self):
        # The authority claims an absent Commit Mono degrades to a monospace
        # face. SwiftUI's .custom miss substitutes the PROPORTIONAL system
        # default, so the contract only holds if the emitted font explicitly
        # gates on availability and falls back to design: .monospaced.
        swift = (IOS_ROOT / "Theme" / "Tokens.swift").read_text("utf-8")
        self.assertIn(
            "static let monoAvailable = UIFont(name: monoFamily, size: 12) != nil",
            swift,
        )
        self.assertIn("guard DSType.monoAvailable else {", swift)
        self.assertIn(
            "return .system(textStyle, design: .monospaced).weight(weight)", swift
        )

    def test_icon_matches_generator(self):
        gen = _load_tool("gen_ios_icon")
        committed = (
            IOS_ROOT / "Assets.xcassets" / "AppIcon.appiconset" / "AppIcon1024.png"
        ).read_bytes()
        self.assertEqual(
            gen.generate(), committed,
            "app icon is stale — regenerate: python3 tools/gen_ios_icon.py",
        )


class IosIconAuthorityTest(unittest.TestCase):
    def setUp(self):
        self.gen = _load_tool("gen_ios_icon")
        self.md = (
            REPO_ROOT / "docs" / "design" / "DESIGN_SYSTEM.md"
        ).read_text("utf-8")

    def test_repeated_generation_is_deterministic(self):
        self.assertEqual(self.gen.generate(self.md), self.gen.generate(self.md))

    def test_each_source_color_changes_generated_bytes(self):
        mutations = {
            "icon-background": ("`#0b0e0c`", "`#0b0e0d`"),
            "icon-connector": ("`#6d7a66`", "`#6d7a67`"),
            "icon-amber": ("`#ffb454`", "`#ffb455`"),
        }
        original = self.gen.generate(self.md)
        for slot, (before, after) in mutations.items():
            with self.subTest(slot=slot):
                mutated = self.md.replace(before, after)
                self.assertNotEqual(mutated, self.md, "authority mutation was a no-op")
                self.assertNotEqual(self.gen.generate(mutated), original)

    def test_missing_slots_fail_closed_with_named_error(self):
        for slot in self.gen.ICON_SLOTS:
            with self.subTest(slot=slot):
                mutated = "\n".join(
                    line for line in self.md.splitlines() if f"| `{slot}` |" not in line
                )
                with self.assertRaisesRegex(SystemExit, rf"missing .* slot: {slot}"):
                    self.gen.generate(mutated)

    def test_malformed_slots_fail_closed_with_named_error(self):
        mutations = {
            "icon-background": ("| `icon-background` | `--bg` | dark |",
                                "| `icon-background` | `--missing` | dark |"),
            "icon-connector": ("| `icon-connector` | `#6d7a66` | icon-specific |",
                               "| `icon-connector` | `not-a-color` | icon-specific |"),
            "icon-amber": ("| `icon-amber` | `--amber` | dark |",
                           "| `icon-amber` | `--amber` | sepia |"),
        }
        for slot, (before, after) in mutations.items():
            with self.subTest(slot=slot):
                mutated = self.md.replace(before, after)
                self.assertNotEqual(mutated, self.md, "authority mutation was a no-op")
                with self.assertRaisesRegex(SystemExit, rf"malformed .* slot: {slot}"):
                    self.gen.generate(mutated)

    def test_generator_has_no_hardcoded_color_hex_literals(self):
        source = (REPO_ROOT / "tools" / "gen_ios_icon.py").read_text("utf-8")
        self.assertNotRegex(source, r"#[0-9a-fA-F]{6}")


class IosAuthorityBindingTest(unittest.TestCase):
    """Color, typography-role, and grid tokens are all bound and drift-gated."""

    def setUp(self):
        self.gen = _load_tool("gen_ios_tokens")
        self.md = (
            REPO_ROOT / "docs" / "design" / "DESIGN_SYSTEM.md"
        ).read_text("utf-8")
        self.swift = (IOS_ROOT / "Theme" / "Tokens.swift").read_text("utf-8")

    def test_all_three_authority_tables_parse(self):
        colors = self.gen._colors(self.md)
        grid = self.gen._grid(self.md)
        roles = self.gen._type_roles(self.md)
        self.assertEqual(len(colors), self.gen.EXPECTED_COLOR_SLOTS)
        self.assertTrue(grid, "grid table must yield tokens")
        self.assertTrue(roles, "type-role table must yield roles")

    def test_every_governed_token_reaches_the_swift(self):
        # Each authority-declared color slot, grid token, and type role must
        # appear in the committed output — no class may silently vanish.
        for slug, _dark, _light, _job in self.gen._colors(self.md):
            self.assertIn(f"static let {self.gen._camel(slug)} ", self.swift)
        for token, _value, _job in self.gen._grid(self.md):
            self.assertIn(f"static let {token} ", self.swift)
        for role, *_ in self.gen._type_roles(self.md):
            self.assertIn(f"static let {role} ", self.swift)
        self.assertIn("Role(voice:", self.swift)

    def _assert_drift_fails(self, mutated_md, label):
        """A governed edit that is not regenerated must change the output."""
        self.assertNotEqual(mutated_md, self.md, f"{label}: mutation was a no-op")
        mutated_swift = self.gen.generate(mutated_md)
        self.assertNotEqual(
            mutated_swift, self.swift,
            f"{label}: authority changed but committed Tokens.swift did not — "
            "the drift gate would not catch this",
        )

    def test_color_drift_is_mechanically_detected(self):
        # green dark #7fd962 -> #7fd963
        mutated = self.md.replace("`#7fd962`", "`#7fd963`")
        self._assert_drift_fails(mutated, "color")

    def test_grid_drift_is_mechanically_detected(self):
        # rowPt 20 -> 21 inside IOS-GRID-TOKENS
        mutated = self.md.replace("| `rowPt` | `20` |", "| `rowPt` | `21` |")
        self._assert_drift_fails(mutated, "grid")

    def test_typography_role_drift_is_mechanically_detected(self):
        # question size 17 -> 18 inside IOS-TYPE-ROLES
        mutated = self.md.replace(
            "| `question` | proportional | 17 |",
            "| `question` | proportional | 18 |",
        )
        self._assert_drift_fails(mutated, "typography-role")


class CommitMonoTest(unittest.TestCase):
    def test_vendored_fonts_match_recorded_pins(self):
        fetch = _load_tool("fetch_commit_mono")
        if hasattr(fetch, "MANIFEST"):
            for entry in fetch.MANIFEST["files"]:
                if not entry["path"].endswith(".otf"):
                    continue
                pin = entry["sha256"]
                filename = entry["path"]
                with self.subTest(font=filename):
                    self.assertNotEqual(pin, "TBD", "record the sha256 pin")
                    blob = (FONT_DIR / filename).read_bytes()
                    self.assertEqual(hashlib.sha256(blob).hexdigest(), pin)
        else:
            for filename, (_url, pin) in fetch.FONTS.items():
                with self.subTest(font=filename):
                    self.assertNotEqual(pin, "TBD", "record the sha256 pin")
                    blob = (FONT_DIR / filename).read_bytes()
                    self.assertEqual(hashlib.sha256(blob).hexdigest(), pin)

    def test_license_ships_with_the_fonts(self):
        text = (FONT_DIR / "LICENSE.txt").read_text("utf-8")
        self.assertIn("SIL Open Font License", text)

    def test_structural_glyph_coverage(self):
        fetch = _load_tool("fetch_commit_mono")
        if hasattr(fetch, "MANIFEST"):
            fonts = [e["path"] for e in fetch.MANIFEST["files"] if e["path"].endswith(".otf")]
        else:
            fonts = list(fetch.FONTS)
        for filename in fonts:
            blob = (FONT_DIR / filename).read_bytes()
            for char in REQUIRED_GLYPHS:
                with self.subTest(font=filename, glyph=char):
                    self.assertNotEqual(
                        _cmap_glyph_id(blob, ord(char)), 0,
                        f"U+{ord(char):04X} {char!r} missing from {filename} — "
                        "it would cascade to another face and break alignment",
                    )

    def test_manifest_covers_both_otfs_and_license(self):
        fetch = _load_tool("fetch_commit_mono")
        self.assertTrue(hasattr(fetch, "MANIFEST"), "MANIFEST must exist")
        manifest = fetch.MANIFEST
        self.assertIn("tag", manifest)
        self.assertIn("files", manifest)
        paths = {entry["path"] for entry in manifest["files"]}
        self.assertIn("CommitMonoV142-400Regular.otf", paths)
        self.assertIn("CommitMonoV142-700Regular.otf", paths)
        self.assertIn("LICENSE.txt", paths)
        for entry in manifest["files"]:
            self.assertIn("path", entry)
            self.assertIn("url", entry)
            self.assertIn("sha256", entry)
            self.assertNotEqual(entry["sha256"], "TBD")
            self.assertTrue(entry["sha256"], "sha256 pin must be recorded")
        license_entries = [e for e in manifest["files"] if e["path"] == "LICENSE.txt"]
        self.assertEqual(len(license_entries), 1)
        license_pin = license_entries[0]["sha256"]
        blob = (FONT_DIR / "LICENSE.txt").read_bytes()
        self.assertEqual(hashlib.sha256(blob).hexdigest(), license_pin)


class CommitMonoTransactionTest(unittest.TestCase):
    """Staged, fully-validated, atomically-published transaction."""

    def _real_blobs(self):
        fetch = _load_tool("fetch_commit_mono")
        manifest = fetch.MANIFEST
        blobs = {}
        for entry in manifest["files"]:
            url = entry["url"]
            path = entry["path"]
            blobs[url] = (FONT_DIR / path).read_bytes()
        return blobs

    def _manifest(self):
        fetch = _load_tool("fetch_commit_mono")
        return fetch.MANIFEST

    def _snapshot(self, dest_dir: Path):
        snap = {}
        for entry in self._manifest()["files"]:
            p = dest_dir / entry["path"]
            snap[entry["path"]] = p.read_bytes() if p.exists() else None
        return snap

    def _assert_dest_unchanged(self, before, dest_dir: Path):
        for entry in self._manifest()["files"]:
            path = entry["path"]
            p = dest_dir / path
            expected = before[path]
            if expected is None:
                self.assertFalse(p.exists(), f"{path} should not exist after failed publish")
            else:
                self.assertTrue(p.exists(), f"{path} missing after failed publish")
                self.assertEqual(p.read_bytes(), expected, f"{path} byte mismatch after failed publish")

    def test_success_publishes_all_members_matching_manifest(self):
        fetch = _load_tool("fetch_commit_mono")
        manifest = fetch.MANIFEST
        blobs = self._real_blobs()
        def downloader(url: str) -> bytes:
            return blobs[url]
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "dest"
            dest.mkdir()
            # Pre-fill dest with old bytes to prove atomic overwrite.
            for entry in manifest["files"]:
                (dest / entry["path"]).write_bytes(b"old-" + entry["path"].encode())
            staging = Path(tmp) / "staging"
            result = fetch.fetch_all(dest_dir=dest, downloader=downloader, manifest=manifest, staging_dir=staging)
            self.assertEqual(result, 0)
            for entry in manifest["files"]:
                path = entry["path"]
                pin = entry["sha256"]
                blob = (dest / path).read_bytes()
                self.assertEqual(hashlib.sha256(blob).hexdigest(), pin, f"sha mismatch for {path}")
                self.assertEqual(blob, blobs[entry["url"]], f"byte mismatch for {path}")
                if path.endswith(".otf"):
                    self.assertEqual(fetch.postscript_name(blob), Path(path).stem)
                else:
                    self.assertIn("SIL Open Font License", blob.decode("utf-8"))
            self.assertFalse(staging.exists(), "staging storage must be removed after success")

    def test_success_with_internal_temp_staging_also_cleans_up(self):
        fetch = _load_tool("fetch_commit_mono")
        manifest = fetch.MANIFEST
        blobs = self._real_blobs()
        def downloader(url: str) -> bytes:
            return blobs[url]
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "dest"
            dest.mkdir()
            result = fetch.fetch_all(dest_dir=dest, downloader=downloader, manifest=manifest, staging_dir=None)
            self.assertEqual(result, 0)
            # No staging dir to check when using internal temp, but dest must be correct.
            for entry in manifest["files"]:
                self.assertEqual((dest / entry["path"]).read_bytes(), blobs[entry["url"]])

    def test_second_font_hash_failure_leaves_every_byte_unchanged(self):
        fetch = _load_tool("fetch_commit_mono")
        manifest = fetch.MANIFEST
        blobs = self._real_blobs()
        second_url = manifest["files"][1]["url"]
        def downloader(url: str) -> bytes:
            if url == second_url:
                b = blobs[url]
                return b[:-1] + bytes([b[-1] ^ 0x01])
            return blobs[url]
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "dest"
            dest.mkdir()
            for entry in manifest["files"]:
                (dest / entry["path"]).write_bytes(b"old-" + entry["path"].encode())
            before = self._snapshot(dest)
            staging = Path(tmp) / "staging2"
            result = fetch.fetch_all(dest_dir=dest, downloader=downloader, manifest=manifest, staging_dir=staging)
            self.assertNotEqual(result, 0)
            self._assert_dest_unchanged(before, dest)
            self.assertFalse(staging.exists(), "staging must be removed after hash failure")

    def test_hash_failure_leaves_every_byte_unchanged(self):
        fetch = _load_tool("fetch_commit_mono")
        manifest = fetch.MANIFEST
        blobs = self._real_blobs()
        first_url = manifest["files"][0]["url"]
        def downloader(url: str) -> bytes:
            if url == first_url:
                return b"corrupt"
            return blobs[url]
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "dest"
            dest.mkdir()
            for entry in manifest["files"]:
                (dest / entry["path"]).write_bytes(b"old-" + entry["path"].encode())
            before = self._snapshot(dest)
            staging = Path(tmp) / "staging-hash"
            result = fetch.fetch_all(dest_dir=dest, downloader=downloader, manifest=manifest, staging_dir=staging)
            self.assertNotEqual(result, 0)
            self._assert_dest_unchanged(before, dest)
            self.assertFalse(staging.exists(), "staging must be removed after hash failure")

    def test_postscript_name_failure_leaves_every_byte_unchanged(self):
        fetch = _load_tool("fetch_commit_mono")
        manifest = fetch.MANIFEST
        blobs = self._real_blobs()
        original = fetch.postscript_name
        def fake_ps(blob: bytes) -> str:
            try:
                real = original(blob)
            except Exception:
                return "BAD"
            # Corrupt the 700 font's PS name.
            if real == "CommitMonoV142-700Regular":
                return "WrongPSName"
            return real
        fetch.postscript_name = fake_ps
        try:
            def downloader(url: str) -> bytes:
                return blobs[url]
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "dest"
                dest.mkdir()
                for entry in manifest["files"]:
                    (dest / entry["path"]).write_bytes(b"old-" + entry["path"].encode())
                before = self._snapshot(dest)
                staging = Path(tmp) / "staging-ps"
                result = fetch.fetch_all(dest_dir=dest, downloader=downloader, manifest=manifest, staging_dir=staging)
                self.assertNotEqual(result, 0)
                self._assert_dest_unchanged(before, dest)
                self.assertFalse(staging.exists(), "staging must be removed after PS name failure")
        finally:
            fetch.postscript_name = original

    def test_license_failure_leaves_every_byte_unchanged(self):
        fetch = _load_tool("fetch_commit_mono")
        manifest = fetch.MANIFEST
        blobs = self._real_blobs()
        license_url = next(e["url"] for e in manifest["files"] if e["path"] == "LICENSE.txt")
        def downloader(url: str) -> bytes:
            if url == license_url:
                return b"bad license without required phrase"
            return blobs[url]
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "dest"
            dest.mkdir()
            for entry in manifest["files"]:
                (dest / entry["path"]).write_bytes(b"old-" + entry["path"].encode())
            before = self._snapshot(dest)
            staging = Path(tmp) / "staging-lic"
            result = fetch.fetch_all(dest_dir=dest, downloader=downloader, manifest=manifest, staging_dir=staging)
            self.assertNotEqual(result, 0)
            self._assert_dest_unchanged(before, dest)
            self.assertFalse(staging.exists(), "staging must be removed after license failure")

    def test_license_content_failure_leaves_every_byte_unchanged(self):
        fetch = _load_tool("fetch_commit_mono")
        blobs = self._real_blobs()
        # Custom manifest where license pin matches bad content but content check fails.
        bad_license = b"bad license without required phrase"
        bad_pin = hashlib.sha256(bad_license).hexdigest()
        manifest = {
            "tag": fetch.MANIFEST["tag"],
            "files": [
                fetch.MANIFEST["files"][0],
                fetch.MANIFEST["files"][1],
                {"path": "LICENSE.txt", "url": fetch.MANIFEST["files"][2]["url"], "sha256": bad_pin},
            ],
        }
        license_url = manifest["files"][2]["url"]
        def downloader(url: str) -> bytes:
            if url == license_url:
                return bad_license
            return blobs[url]
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "dest"
            dest.mkdir()
            for entry in manifest["files"]:
                (dest / entry["path"]).write_bytes(b"old-" + entry["path"].encode())
            before = self._snapshot(dest)
            staging = Path(tmp) / "staging-lic-content"
            result = fetch.fetch_all(dest_dir=dest, downloader=downloader, manifest=manifest, staging_dir=staging)
            self.assertNotEqual(result, 0)
            self._assert_dest_unchanged(before, dest)
            self.assertFalse(staging.exists(), "staging must be removed after license content failure")

    def test_staging_removed_after_failure_even_without_explicit_dir(self):
        fetch = _load_tool("fetch_commit_mono")
        manifest = fetch.MANIFEST
        blobs = self._real_blobs()
        first_url = manifest["files"][0]["url"]
        def downloader(url: str) -> bytes:
            if url == first_url:
                return b"bad"
            return blobs[url]
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "dest"
            dest.mkdir()
            before = self._snapshot(dest)
            # Use internal temp staging; we cannot observe its path directly,
            # but we can verify dest unchanged and no exception leaks.
            result = fetch.fetch_all(dest_dir=dest, downloader=downloader, manifest=manifest, staging_dir=None)
            self.assertNotEqual(result, 0)
            self._assert_dest_unchanged(before, dest)



class EngineMixerParityTest(unittest.TestCase):
    def test_native_requests_and_evidence_share_phase_vocabulary(self):
        store = (IOS_ROOT / "Store" / "AppStore.swift").read_text("utf-8")
        backlog = (IOS_ROOT / "Screens" / "BacklogView.swift").read_text("utf-8")
        models = (IOS_ROOT / "Models" / "Models.swift").read_text("utf-8")
        decision = (IOS_ROOT / "Screens" / "DecisionCardView.swift").read_text("utf-8")
        detail = (IOS_ROOT / "Screens" / "MissionDetailView.swift").read_text("utf-8")
        for field in ("executionEngine", "reviewEngine"):
            self.assertIn(field, store)
        for label in ('"Plan with"', '"Execute with"', '"Review with"'):
            self.assertIn(label, backlog)
        self.assertIn("executionFallbackReason", models)
        self.assertIn('"Planning not recorded"', models)
        self.assertIn('"Execution automatic"', models)
        self.assertIn('"Review independent order"', models)
        self.assertNotIn('let execute = execution ?? "?"', models)
        self.assertIn('PackTextRow(label: "engines"', decision)
        self.assertIn('PackTextRow(label: "engines"', detail)
        self.assertIn("requested_reviewer_engine", detail)

    def test_mission_detail_renders_model_row_from_payload(self):
        detail = (IOS_ROOT / "Screens" / "MissionDetailView.swift").read_text("utf-8")
        self.assertIn('PackTextRow(label: "model"', detail)
        self.assertIn('raw["mission"]?["model"]?.string', detail)
        web = (REPO_ROOT / "agentos" / "web" / "app.js").read_text("utf-8")
        self.assertIn("<dt>Model</dt>", web)
        self.assertIn("esc(mission.model)", web)

    def test_retired_idea_job_retry_is_suppressed_on_native_work_surface(self):
        models = (IOS_ROOT / "Models" / "Models.swift").read_text("utf-8")
        work = (IOS_ROOT / "Screens" / "WorkView.swift").read_text("utf-8")
        self.assertIn("retryAvailable", models)
        self.assertIn("retryUnavailableReason", models)
        self.assertIn("if job.canRetry", work)
        self.assertIn("Idea closed · retry unavailable", work)

    def test_permanent_job_dismissal_is_available_on_native_work_surface(self):
        models = (IOS_ROOT / "Models" / "Models.swift").read_text("utf-8")
        store = (IOS_ROOT / "Store" / "AppStore.swift").read_text("utf-8")
        work = (IOS_ROOT / "Screens" / "WorkView.swift").read_text("utf-8")
        self.assertIn("dismissAvailable", models)
        self.assertIn("var canDismiss", models)
        self.assertIn("func dismissJob", store)
        self.assertIn('client.post("jobs/\\(id)/dismiss"', store)
        self.assertIn("else if job.canDismiss", work)
        self.assertIn('ActionButton(title: "Dismiss"', work)
        self.assertIn('ActionButton(title: "Retry"', work)
        self.assertIn("private func handle(", work)
        self.assertIn("actionFeedback = message", work)
        self.assertIn('failure: "Retry couldn’t start"', work)
        self.assertIn('failure: "Dismiss couldn’t finish"', work)
        self.assertIn('actionFeedback = "\\(failure). \\(message)"', work)
        self.assertIn(".font(DSType.caption.font)", work)
        self.assertIn(
            ".lineLimit(typeSize.isAccessibilitySize ? nil : 3)", work)
        self.assertNotIn('actionFeedback = "Action failed:', work)
        self.assertIn('forKey: "agentos-prove-job-retry"', work)


class ResidualParityTest(unittest.TestCase):
    def test_locale_offset_and_operator_clock_formatter_contract(self):
        source = (IOS_ROOT / "Models" / "Format.swift").read_text("utf-8")
        self.assertIn("ISO8601DateFormatter", source)
        self.assertIn(".withFractionalSeconds", source)
        self.assertIn("formatter.locale = .current", source)
        self.assertIn("formatter.calendar = .current", source)
        self.assertIn("formatter.timeZone = .current", source)
        self.assertIn("formatter.timeStyle = .short", source)
        self.assertNotIn('dateFormat = "HH:mm"', source)
        self.assertNotIn("String(raw.prefix(19))", source)

    def test_ipad_work_canvas_is_editable_persistent_and_recoverable(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text(
            "utf-8")
        for value in (
            "ProductCanvasSectionCard", ".highPriorityGesture(",
            "DragGesture(minimumDistance: 3)",
            "ProductAccessibleCanvasCard",
            '"Sections use a list for larger text.',
            "canvasBoardWidth * canvasScale",
            ".frame(width: 288 * scale, height: 180 * scale",
            "value.translation.width / scale",
            "value.translation.height / scale",
            'Picker("Work view"',
            ".frame(maxWidth: horizontalSizeClass == .regular ? 480 : .infinity)",
            ".keyboardShortcut(shortcut, modifiers: [])",
            "await client.reviseProductCanvas", "baseRevisionDigest:",
            "case .unsaved(let message):", 'Button("Try Again")',
            "case .conflict:", 'Button("Reload")', "case .readOnly:",
            'Label("Read-only", systemImage: "lock")',
            "ProductCanvasReviewCard", "compactCanvasReview(work)",
            'Review here. Arrange on iPad or desktop.',
        ):
            self.assertIn(value, consumer)
        self.assertIn('"work/\\(workID)/revisions"', consumer)
        self.assertIn("agent: true", consumer)
        self.assertIn('string(forKey: "agentos-canvas-move")', consumer)

    def test_ipad_canvas_pointer_menu_targets_and_unfocused_shortcuts(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text("utf-8")
        ui = (IOS_ROOT.parent / "AgentOSUITests" /
              "CanvasInteractionUITests.swift").read_text("utf-8")
        card = consumer.split("private struct ProductCanvasSectionCard:", 1)[1].split(
            "private struct ProductAccessibleCanvasCard:", 1)[0]
        self.assertIn(".hoverEffect(.lift)", card)
        menu = card.split(".contextMenu {", 1)[1].split(".onTapGesture", 1)[0]
        self.assertIn("if !isReadOnly {", menu)
        for direction, x, y in (("left", -20, 0), ("up", 0, -20),
                                ("down", 0, 20), ("right", 20, 0)):
            self.assertIn(f'Button("Move {direction}") {{ move(CGSize(width: {x}, height: {y})) }}', menu)
        self.assertIn('"Edit note" : "Add note", action: editNote)', menu)
        self.assertIn(".disabled(isReadOnly)", menu)
        self.assertIn(".disabled(isSaving)", menu)
        board = consumer.split("private func canvasDetail(", 1)[1].split(
            "private func canvasKeyboardCommands(", 1)[0]
        self.assertIn("moveCanvasItem(card.id, by: delta,", board)
        self.assertIn("editNote: { editCanvasNote(card) }", board)
        self.assertIn(".overlay { canvasKeyboardCommands(work).opacity(0)", board)
        commands = consumer.split("private func canvasKeyboardCommands(", 1)[1].split(
            "@ViewBuilder", 1)[0]
        self.assertNotIn(".hidden()", commands)
        self.assertNotIn(".onKeyPress", consumer)
        # A shortcut keeps the action of the first render (seen on the iPad
        # simulator, 2026-11-11: Command-] never left the second card and
        # Shift+arrow moved the card selected at launch). Each action reads
        # the Work and the selection when the key is pressed.
        for label, key, offset in (("Next card", "]", 1), ("Previous card", "[", -1)):
            self.assertIn(f'Button("{label}") {{ selectCanvasCard(offset: {offset}) }}\n'
                          f'                .keyboardShortcut("{key}", modifiers: .command)', commands)
        for direction, x, y in (("left", -100, 0), ("up", 0, -100),
                                ("down", 0, 100), ("right", 100, 0)):
            self.assertIn(f'Button("Move {direction} 100 points") {{ moveSelectedCanvasCard('
                          f'by: CGSize(width: {x}, height: {y})) }}\n'
                          f'                .keyboardShortcut(.{direction}Arrow, modifiers: .shift)', commands)
        for helper in ("private func selectCanvasCard(offset: Int) {",
                       "private func moveSelectedCanvasCard(by delta: CGSize) {"):
            self.assertIn("guard case .loaded(let work) = content", commands.split(helper, 1)[1].split("\n    }", 1)[0])
        view = commands.split("HStack {", 1)[1].split("private func selectCanvasCard(", 1)[0]
        for stale in ("selectedCanvasID", "cardID:", "work:"):
            self.assertNotIn(stale, view)
        move = consumer.split("private func moveButton(", 1)[1].split(
            "private func canvasPositionLabel(", 1)[0]
        self.assertIn(".keyboardShortcut(shortcut, modifiers: [])", move)
        note = consumer.split("private func canvasNoteButton(", 1)[1].split(
            "private func editCanvasNote(", 1)[0]
        for control in (move, note):
            self.assertIn(".frame(minWidth: DS.touchMinPt, minHeight: DS.touchMinPt)", control)
            self.assertIn(".buttonStyle(.bordered)", control)
            self.assertIn(".disabled(isSavingCanvas || canvasSaveState == .readOnly)", control)
        tokens = (IOS_ROOT / "Theme" / "Tokens.swift").read_text("utf-8")
        self.assertRegex(tokens, r"touchMinPt\s*: CGFloat = 44")
        for name in ("testContextMenuMovePersistsCanvasPosition",
                     "testCommandSelectionAndShiftArrowPersistCanvasPosition",
                     "testCanvasMoveAndNoteControlsHave44PointTargets"):
            self.assertIn(f"func {name}()", ui)
        self.assertIn('app.typeKey("]", modifierFlags: .command)', ui)
        self.assertIn('"canvas-section-section-3"].images["Selected"]', ui)
        self.assertIn("app.typeKey(.rightArrow, modifierFlags: .shift)", ui)
        for value in ('XCTAssertEqual(saved.x, 44)', 'XCTAssertEqual(saved.x, 444)',
                      'XCTAssertEqual(saved.y, 24)', 'latestCanvasItem(id: "section-3")',
                      'control.frame.width, 44', 'control.frame.height, 44',
                      '/api/v1/proof-state', '"idea-I-WORK-1"'):
            self.assertIn(value, ui)

    def test_ipad_canvas_compares_revisions_and_undoes_the_arrangement(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text("utf-8")
        models = (IOS_ROOT / "Models" / "ProductModels.swift").read_text("utf-8")
        ui = (IOS_ROOT.parent / "AgentOSUITests" /
              "CanvasInteractionUITests.swift").read_text("utf-8")
        content = models.split("struct ProductWorkContent:", 1)[1].split("}", 1)[0]
        self.assertIn("var canvasChanges: ProductCanvasChanges?", content)
        changes = models.split("struct ProductCanvasChanges:", 1)[1].split("}", 1)[0]
        for value in (
            "var previousRevisionNumber: Int?", "var moved: [String]",
            "var added: [String]", "var removed: [String]",
            "var annotated: [String]",
        ):
            self.assertIn(value, changes)
        detail = models.split("struct ProductWorkDetail:", 1)[1].split("}", 1)[0]
        self.assertIn("var canvasUndoAvailable: Bool?", detail)

        canvas = consumer.split("private func canvasDetail(", 1)[1].split(
            "private func accessibleCanvas(", 1)[0]
        self.assertIn("canvasRevisionBar(work)", canvas)
        for value in (
            "let previous = changes?.previousRevisionNumber",
            "if let previous {",
            'title: "Compare with revision \\(previous)"',
            "showCanvasCompare.toggle()",
            "if showCanvasCompare, let changes, let previous {",
            'if work.canvasUndoAvailable == true {',
            'title: "Undo arrangement", busy: isSavingCanvas',
            "await undoCanvasArrangement(in: work)",
            'ActionButton(', "CardView {", "SectionHeader(title: group.title)",
            ".font(DSType.narrative.font)", ".foregroundStyle(DS.ink)",
            ".font(DSType.caption.font)", ".foregroundStyle(DS.inkDim)",
            '"canvas-compare-panel"', '"canvas-compare-\\(group.kind)"',
            '"canvas-compare-\\(group.kind)-heading"',
            '"canvas-compare-\\(group.kind)-row-\\(id)"',
            "Text(canvasSectionHeading(id, in: work))",
            "work.content.sections[index].heading", "return id",
        ):
            self.assertIn(value, canvas)
        for kind, title in (("moved", "Moved"), ("added", "Added"),
                            ("removed", "Removed"), ("annotated", "Annotated")):
            self.assertIn(f'("{kind}", "{title}", changes.{kind})', canvas)
        self.assertNotIn("Color(", canvas)
        self.assertNotIn(".font(.system(", canvas)

        undo = canvas.split("private func undoCanvasArrangement(", 1)[1]
        for value in (
            "work.canvasUndoAvailable == true else { return }",
            "try await client.undoProductSuggestion(",
            "workID: work.workId",
            "baseRevisionDigest: work.revision.digest",
            "content = .loaded(updated)",
            "canvasItems = seededCanvasItems(updated)",
            "canvasSaveState = .saved(updated.revision.number)",
            'error.httpStatus == 409 && error.code == "work.read_only"',
            "canvasSaveState = .readOnly",
            "where error.httpStatus == 409 {",
            "canvasSaveState = .conflict",
        ):
            self.assertIn(value, undo)
        self.assertIn('"work/\\(workID)/undo"', consumer)

        test = ui.split("func testCompareAndUndoCanvasRevision()", 1)[1].split(
            "private func button(", 1)[0]
        self.assertIn("tests.canvas_revision_fixture", ui.split(
            "func testCompareAndUndoCanvasRevision()", 1)[0][-400:])
        for value in (
            '"http://127.0.0.1:8767/api/v1/canvas-fixture/history"',
            'seed.httpMethod = "POST"',
            '"Compare with revision 1"',
            'for kind in ["moved", "added", "removed", "annotated"]',
            '"canvas-compare-\\(kind)-heading"',
            '"canvas-compare-\\(kind)-row-"',
            "XCTAssertEqual(rows.count, 1",
            'let undo = button(app, labeled: "Undo arrangement")',
            "XCTAssertTrue(undo.exists)", "undo.tap()",
            '"Saved · Revision 3"',
            'XCTAssertFalse(button(app, labeled: "Undo arrangement").exists)',
        ):
            self.assertIn(value, test)
        self.assertLess(test.index("XCTAssertTrue(undo.exists)"),
                        test.index('"Saved · Revision 3"'))
        self.assertLess(test.index('"Saved · Revision 3"'),
                        test.index('XCTAssertFalse(button(app, labeled: "Undo arrangement")'))

    def test_canvas_item_notes_decode_edit_save_and_survive_relaunch(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text("utf-8")
        models = (IOS_ROOT / "Models" / "ProductModels.swift").read_text("utf-8")
        contract = (IOS_ROOT.parent / "AgentOSContractTests" /
                    "ContractDecodeTests.swift").read_text("utf-8")
        ui = (IOS_ROOT.parent / "AgentOSUITests" /
              "CanvasInteractionUITests.swift").read_text("utf-8")
        item = models.split("struct ProductWorkCanvasItem:", 1)[1].split("}", 1)[0]
        self.assertIn("var note: String? = nil", item)
        for value in (
            '"note": "Check the iPad layout."',
            '{"id": "section-1", "x": 344, "y": 24}',
            'XCTAssertEqual(workDetail.content.canvas.items[0].note,',
            'XCTAssertNil(workDetail.content.canvas.items[1].note)',
        ):
            self.assertIn(value, contract)
        for value in (
            'Text(card.note?.isEmpty == false ? "Edit note" : "Add note")',
            'canvasNoteDraft = card.note ?? ""',
            'set: { canvasNoteDraft = String($0.prefix(500)) }',
            '.accessibilityIdentifier("canvas-note-editor")',
            'Button("Save note")',
            'annotated.note = canvasItems.first { $0.id == card.id }?.note',
            'saved[card.id] ?? ProductWorkCanvasItem(',
            '.font(DSType.narrative.font)',
            '.background(DS.surface)',
        ):
            self.assertIn(value, consumer)
        move_bar = consumer.split('private func canvasMoveBar(', 1)[1].split(
            'private func canvasNoteButton(', 1)[0]
        self.assertEqual(move_bar.count('canvasNoteButton(card)'), 2)
        list_mode = consumer.split('private func accessibleCanvas(', 1)[1].split(
            'private func compactCanvasReview(', 1)[0]
        self.assertIn('canvasNoteButton(card)', list_mode)
        note_button = consumer.split('private func canvasNoteButton(', 1)[1].split(
            'private func canvasNoteEditor(', 1)[0]
        self.assertIn('.disabled(isSavingCanvas || canvasSaveState == .readOnly)',
                      note_button)
        save = consumer.split('private func saveCanvas(', 1)[1].split(
            'private static func workContentKey(', 1)[0]
        for value in (
            'canvasItems[index].note = String(canvasNoteDraft.prefix(500))',
            'await client.reviseProductCanvas(',
            'baseRevisionDigest: work.revision.digest', 'items: canvasItems',
            'canvasSaveState = .saved(updated.revision.number)',
            'editingCanvasNoteID = nil', 'canvasSaveState = .conflict',
            'canvasSaveState = .unsaved(productErrorMessage(error))',
        ):
            self.assertIn(value, save)
        # Failed/conflicting saves retain both the typed draft and posted items.
        failure = save.split('} catch let error as APIError where error.httpStatus == 409 {', 1)[1]
        self.assertNotIn('canvasNoteDraft =', failure)
        self.assertNotIn('canvasItems =', failure)
        for card_type, next_type in (
            ('ProductCanvasReviewCard', 'ProductCanvasSectionCard'),
            ('ProductCanvasSectionCard', 'ProductAccessibleCanvasCard'),
            ('ProductAccessibleCanvasCard', 'ProductWorkRow'),
        ):
            card = consumer.split(f'private struct {card_type}:', 1)[1].split(
                f'private struct {next_type}:', 1)[0]
            self.assertIn('ProductCanvasNote(note: card.note)', card)
        note_test = ui.split('func testCanvasNoteSurvivesSaveAndRelaunch()', 1)[1].split(
            'func testLandscapeCanvasUsesTheNativeSplitWorkspace()', 1)[0]
        for value in (
            '"canvas-section-section-2"', 'app.buttons["Add note"].tap()',
            'app.textViews["canvas-note-editor"]', 'editor.typeText(note)',
            'app.buttons["Save note"].tap()', '"Saved · Revision 2"',
            'let saved = try await latestCanvasItem()',
            'XCTAssertEqual(saved.note, note)', 'app.terminate()',
            'app.launch()', 'XCTAssertTrue(card.label.contains(note))',
            'app.buttons["Edit note"]',
        ):
            self.assertIn(value, note_test)
        self.assertIn('item["note"] as? String', ui)

    def test_native_work_note_editing_is_persistent_and_conflict_safe(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text(
            "utf-8")
        for value in (
            '"Add context or a question…"',
            'accessibilityIdentifier("work-note-draft")',
            'accessibilityLabel("Save context")',
            '.safeAreaInset(edge: .bottom',
            '"Unsaved on this device"',
            '"Changed elsewhere. Your draft is still here."',
            '"This Work is read-only. Your draft is kept on this device."',
            'func reviseProductNote(',
            'baseRevisionDigest: work.revision.digest',
            'UserDefaults.standard.set(draft, forKey: key)',
            'Button("Keep working")',
            'await prepareHandoff(work)',
        ):
            self.assertIn(value, consumer)
        self.assertIn('Button(action, action: perform)', consumer)

    def test_large_type_ipad_sidebars_stay_scannable(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text(
            "utf-8")
        self.assertIn("ProductBuildRow(build: build, isSidebar: true)", consumer)
        self.assertIn("ProductVisualRow(item: visual, isSidebar: true)", consumer)
        self.assertGreaterEqual(
            consumer.count("isSidebar && typeSize.isAccessibilitySize"), 2)

    def test_ipad_supports_standard_workspace_orientations(self):
        project = (IOS_ROOT.parent / "project.yml").read_text("utf-8")
        self.assertIn('TARGETED_DEVICE_FAMILY: "1,2"', project)
        self.assertIn('"UISupportedInterfaceOrientations~ipad":', project)
        for orientation in (
            "UIInterfaceOrientationPortrait",
            "UIInterfaceOrientationPortraitUpsideDown",
            "UIInterfaceOrientationLandscapeLeft",
            "UIInterfaceOrientationLandscapeRight",
        ):
            self.assertIn(f"- {orientation}", project)
        self.assertIn(
            'INFOPLIST_KEY_UISupportedInterfaceOrientations: "UIInterfaceOrientationPortrait"',
            project,
        )
    def test_native_headers_avoid_scale_compression(self):
        components = (IOS_ROOT / "Theme" / "Components.swift").read_text("utf-8")
        work = (IOS_ROOT / "Screens" / "WorkView.swift").read_text("utf-8")
        section = components.split("struct SectionHeader", 1)[1].split("// MARK:", 1)[0]
        project_menu = work.split("private var projectMenu", 1)[1].split(
            "private var brainRepositoryMismatch", 1)[0]
        self.assertIn("fixedSize(horizontal: false, vertical: true)", section)
        self.assertIn(".navigationTitle(\"Operations\")", work)
        self.assertIn(".lineLimit(1)", project_menu)
        self.assertNotIn("minimumScaleFactor", section)
        self.assertNotIn("minimumScaleFactor", project_menu)

    def test_operator_status_controls_scale_with_dynamic_type(self):
        components = (IOS_ROOT / "Theme" / "Components.swift").read_text("utf-8")
        work = (IOS_ROOT / "Screens" / "WorkView.swift").read_text("utf-8")
        brain = (IOS_ROOT / "Screens" / "BrainView.swift").read_text("utf-8")
        backlog = (IOS_ROOT / "Screens" / "BacklogView.swift").read_text("utf-8")
        history = (IOS_ROOT / "Screens" / "HistoryView.swift").read_text("utf-8")
        settings = (IOS_ROOT / "Screens" / "SettingsView.swift").read_text("utf-8")
        decision = (IOS_ROOT / "Screens" / "DecisionCardView.swift").read_text("utf-8")
        mission = (IOS_ROOT / "Screens" / "MissionDetailView.swift").read_text("utf-8")
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text("utf-8")
        status = components.split("struct StatusToken", 1)[1].split(
            "/// SF Symbol + token", 1)[0]
        action = components.split("struct ActionButton", 1)[1].split(
            "// MARK: - Banners", 1)[0]
        section = components.split("struct SectionHeader", 1)[1].split(
            "// MARK:", 1)[0]
        self.assertIn(".font(.caption.weight(.semibold))", status)
        self.assertIn(".font(.caption2.weight(.semibold))", status)
        self.assertIn(".font(DSType.narrative.font.weight(.semibold))", action)
        self.assertIn(".font(.caption.weight(.semibold))", section)
        self.assertNotIn(".font(.system(size:", status)
        self.assertNotIn(".font(.system(size:", action)
        self.assertNotIn(".font(.system(size:", section)
        self.assertIn("if typeSize.isAccessibilitySize", work)
        self.assertIn("brainModeLabel(enabled: enabled, reachability: reachability)", work)
        self.assertIn("private var jobAction: some View", work)
        mission_row = work.split("private struct MissionRow", 1)[1]
        self.assertIn("@Environment(\\.dynamicTypeSize)", mission_row)
        self.assertIn(
            ".lineLimit(typeSize.isAccessibilitySize ? nil : 2)",
            mission_row,
        )
        review_action = brain.split('Text("Review decision")', 1)[1].split(
            ".accessibilityLabel", 1
        )[0]
        self.assertIn(
            ".font(DSType.narrative.font.weight(.semibold))", review_action
        )
        self.assertNotIn(".font(.system(size:", review_action)
        backlog_row = backlog.split("private func backlogRow", 1)[1].split(
            "private func ideaDetail", 1
        )[0]
        self.assertIn(
            ".lineLimit(typeSize.isAccessibilitySize ? nil : 2)",
            backlog_row,
        )
        self.assertIn(
            ".lineLimit(typeSize.isAccessibilitySize ? nil : 1)",
            backlog_row,
        )
        history_row = history.split("private func row", 1)[1].split(
            "private func meta", 1
        )[0]
        self.assertIn("if typeSize.isAccessibilitySize", history_row)
        self.assertIn(
            ".lineLimit(typeSize.isAccessibilitySize ? nil : 2)",
            history_row,
        )
        self.assertIn(
            ".lineLimit(typeSize.isAccessibilitySize ? nil : 3)", settings)
        accessibility_header = decision.split(
            "if typeSize >= .accessibility1", 1
        )[1].split("} else {", 1)[0]
        self.assertNotIn(".lineLimit(", accessibility_header)
        self.assertIn(
            ".lineLimit(typeSize.isAccessibilitySize ? nil : 3)", mission)
        related_builds = consumer.split(
            'workSectionLabel("Builds")', 1
        )[1].split("if work.handoff.eligible", 1)[0]
        self.assertIn("typeSize.isAccessibilitySize", related_builds)
        self.assertIn("? nil : 3", related_builds)
        self.assertNotIn("withAnimation", brain)
        self.assertIn("@Environment(\\.accessibilityReduceMotion)", decision)
        self.assertIn("reduceMotion || highlighted ? nil", decision)

    def test_vocabulary_and_field_labels_match_web(self):
        components = (IOS_ROOT / "Theme" / "Components.swift").read_text("utf-8")
        css = (REPO_ROOT / "agentos" / "web" / "style.css").read_text("utf-8")
        self.assertIn(
            'case "CANCELLED": return StateStyle(token: "Cancelled", symbolName: "minus.circle.fill", colorRole: .dim)',
            components)
        self.assertIn(
            'case "MERGED": return StateStyle(token: "Merged", symbolName: "checkmark.circle.fill", colorRole: .green)',
            components)
        self.assertIn(
            'case "SUPERSEDED": return StateStyle(token: "Superseded", symbolName: "minus.circle.fill", colorRole: .dim)',
            components)
        self.assertIn("Image(systemName: state.symbolName)", components)
        for placeholder in ('glyph: "●"', 'glyph: "■"', 'glyph: "✗"'):
            self.assertNotIn(placeholder, components)
        self.assertIn("Text(label.uppercased())", components)
        self.assertIn(".badge.CANCELLED { color:var(--ink3); }", css)
        self.assertIn('.badge::before { content:"["; }', css)
        self.assertNotIn('content:"● ";', css)
        models = (IOS_ROOT / "Models" / "Models.swift").read_text("utf-8")
        work = (IOS_ROOT / "Screens" / "WorkView.swift").read_text("utf-8")
        detail = (IOS_ROOT / "Screens" / "MissionDetailView.swift").read_text("utf-8")
        self.assertIn("var displayedState: String?", models)
        self.assertIn("var supersededBy: String?", models)
        self.assertIn("mission.renderedState", work)
        self.assertIn("m.renderedState", detail)
        self.assertIn(".pack-k { color:var(--ink3); text-transform:uppercase; }", css)

    def test_apns_configuration_is_explicit_and_gated(self):
        # Signing.xcconfig is OWNER-provisioned config: the flag may be YES
        # (paid team, push enabled 2026-07-20) or NO (fresh checkout). The
        # invariant is that the flag exists with an explicit value and the
        # Swift scaffold stays gated on it — never that the owner's choice
        # is NO. (A previous exact-NO assertion broke every mission's
        # verification the moment the owner enabled push.)
        signing = (IOS_ROOT.parent / "Signing.xcconfig").read_text("utf-8")
        project = (IOS_ROOT.parent / "project.yml").read_text("utf-8")
        push = (IOS_ROOT / "Push" / "PushRegistration.swift").read_text("utf-8")
        import re
        self.assertRegex(signing, r"AGENTOS_ENABLE_APNS = (YES|NO)\b")
        self.assertIn("AGENTOS_CODE_SIGN_ENTITLEMENTS", signing)
        self.assertIn("$(AGENTOS_ENABLE_APNS)", project)
        self.assertIn("guard isEnabled else { return }", push)
        self.assertIn("registerForRemoteNotifications", push)
        self.assertIn('"push/devices"', push)
        self.assertNotIn("try? await client.post", push)
        self.assertIn("settings.pushRegistrationStatus = .ready", push)
        self.assertIn("didFailToRegisterForRemoteNotificationsWithError", push)
        self.assertIn("settings?.pushRegistrationStatus = .failed", push)
        configure = push.split("func configure", 1)[1].split("func application", 1)[0]
        self.assertNotIn("requestAuthorization", configure)
        self.assertIn("notificationSettings().authorizationStatus", configure)

    def test_apns_alert_taps_route_the_exact_deep_link(self):
        push = (IOS_ROOT / "Push" / "PushRegistration.swift").read_text("utf-8")
        self.assertIn("UNUserNotificationCenterDelegate", push)
        self.assertIn("notificationCenter.delegate = self", push)
        self.assertIn("didReceive response: UNNotificationResponse", push)
        self.assertIn('userInfo["deep_link"] as? String', push)
        self.assertIn("UIApplication.shared.open(url", push)
        self.assertIn("willPresent notification: UNNotification", push)
        self.assertIn("[.banner, .list, .sound]", push)
        self.assertIn("setNotificationCategories", push)
        for category, title in (
                ("AGENTOS_REVIEW", "Review"),
                ("AGENTOS_REVISE", "Revise"),
                ("AGENTOS_DEFER", "Defer"),
                ("AGENTOS_RESUME", "Resume"),
                ("AGENTOS_VIEW_RESULT", "View result")):
            self.assertIn(f'(\"{category}\", \"{title}\")', push)
        self.assertIn('identifier: "AGENTOS_OPEN"', push)
        self.assertIn(
            "options: [.foreground, .authenticationRequired]", push)

    def test_ipad_builds_use_a_selection_preserving_split_workspace(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text("utf-8")
        builds = consumer.split("struct BuildsView: View", 1)[1].split(
            "private struct ProductBuildDetailView", 1)[0]
        self.assertIn("@Environment(\\.horizontalSizeClass)", builds)
        self.assertIn("NavigationSplitView", builds)
        self.assertIn("NavigationSplitView {\n            NavigationStack {", builds)
        self.assertIn("} detail: {\n            NavigationStack {", builds)
        self.assertIn("List(selection: $selectedBuildID)", builds)
        self.assertIn("ProductBuildDetailView(buildID: selectedBuildID)", builds)
        self.assertIn("Select a Build", builds)
        self.assertIn("case .mission(let buildID):", builds)
        self.assertIn(".onChange(of: horizontalSizeClass)", builds)
        self.assertIn("selectedBuildID ?? proofBuildID", builds)
        self.assertIn('Picker("Builds shown", selection: $listScope)', builds)
        self.assertIn('case needsYou', consumer)
        self.assertIn('case all', consumer)
        self.assertIn('Label("Nothing needs you"', builds)
        self.assertIn('Button("Show all Builds")', builds)
        self.assertIn('filtered(items, scope: .all)', builds)
        self.assertIn('selectedBuildID = filtered(', builds)
        self.assertIn('"Load older Builds"', builds)
        self.assertIn('namespace: .product, query: ["cursor": cursor]', builds)
        self.assertIn('Label("No Builds yet", systemImage: "shippingbox")', builds)
        self.assertIn('Button("View Work", action: showWork)', builds)

    def test_ipad_work_and_library_use_selection_preserving_split_workspaces(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text("utf-8")
        work = consumer.split("struct ConsumerWorkView: View", 1)[1].split(
            "private struct ProductWorkDetailView", 1)[0]
        library = consumer.split("struct LibraryView: View", 1)[1].split(
            "private struct ProductKnowledgeRow", 1)[0]
        visual_detail = consumer.split(
            "private struct ProductVisualDetailView", 1)[1].split(
                "private struct ProductKnowledgeDetailView", 1)[0]

        for source, selection, placeholder in (
            (work, "selectedWorkID", "Select Work"),
            (library, "selectedSelection", "Select a Library item"),
        ):
            self.assertIn("@Environment(\\.horizontalSizeClass)", source)
            self.assertIn("NavigationSplitView", source)
            self.assertIn("NavigationSplitView {\n            NavigationStack {", source)
            self.assertIn("} detail: {\n            NavigationStack {", source)
            self.assertIn(f"selection: ${selection}", source)
            self.assertIn(placeholder, source)
            self.assertIn(".onChange(of: horizontalSizeClass)", source)
            self.assertIn(".navigationSplitViewColumnWidth", source)
            self.assertIn(".navigationSplitViewStyle(.balanced)", source)

        self.assertIn("selectedWorkID ?? proofWorkID", work)
        self.assertIn("ProductWorkDetailView(workID: selectedWorkID)", work)
        self.assertIn('"Load older Work"', work)
        self.assertIn('namespace: .product, query: ["cursor": cursor]', work)
        self.assertIn("selectedSelection ?? proofSelection", library)
        self.assertIn("libraryDetail(selectedSelection)", library)
        self.assertIn("LibrarySelection.visual(visual.id)", library)
        self.assertIn("LibrarySelection.knowledge(item.id)", library)
        self.assertIn(
            ".navigationDestination(for: LibrarySelection.self)", library)
        self.assertIn("ProductVisualDetailView(item: item)", library)
        self.assertIn("ProductWorkDetailView(workID: id)", visual_detail)
        self.assertIn("ProductBuildDetailView(buildID: id)", visual_detail)
        self.assertIn(
            '.accessibilityHint("Opens the source Work")', visual_detail)
        self.assertIn(
            '.accessibilityHint("Opens the source Build")', visual_detail)
        knowledge_detail = consumer.split(
            "private struct ProductKnowledgeDetailView", 1)[1].split(
                "private struct ProductStateLabel", 1)[0]
        self.assertIn('DisclosureGroup("Technical provenance")',
                      knowledge_detail)
        self.assertIn('"Source type",', knowledge_detail)
        self.assertIn('"Source record", value: source, exact: true',
                      knowledge_detail)
        self.assertIn("hasTechnicalProvenance(provenance)", knowledge_detail)
        self.assertIn("ProductBuildDetailView(buildID: build)",
                      knowledge_detail)
        self.assertIn('value: "View source Build"', knowledge_detail)
        self.assertIn(
            '.accessibilityHint("Opens the source Build")', knowledge_detail)
        self.assertIn('Label("Load older Knowledge", systemImage: "arrow.down")', library)
        self.assertIn('query: ["limit": "100"]', library)
        self.assertIn("Showing the 100 most recent Knowledge records.", library)
        self.assertGreaterEqual(library.count("VStack(spacing: 0)"), 2)
        self.assertIn(
            "if horizontalSizeClass == .regular, selectedSelection == nil",
            library)
        self.assertIn(
            "selectedSelection = .visual(visual.id)",
            library)

    def test_failed_build_recovery_links_to_its_server_projected_source_work(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text("utf-8")
        product_models = (
            IOS_ROOT / "Models" / "ProductModels.swift").read_text("utf-8")
        build_detail = consumer.split(
            "private struct ProductBuildDetailView", 1)[1].split(
                "private struct ProductIntentTraceView", 1)[0]

        self.assertIn("var sourceWork: ProductBuildSourceWork?", product_models)
        self.assertIn(
            "recoverySection(recovery, sourceWork: build.sourceWork)",
            build_detail,
        )
        self.assertIn('Label("View source Work", systemImage: "doc.text")',
                      build_detail)
        self.assertIn("ProductWorkDetailView(workID: workID)", build_detail)
        self.assertIn(
            "Opens the Work that this unsuccessful Build came from",
            build_detail,
        )

    def test_consumer_failure_states_offer_an_explicit_retry(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text("utf-8")
        self.assertIn("private struct ProductFailureView: View", consumer)
        self.assertIn('Label("Try Again", systemImage: "arrow.clockwise")', consumer)
        self.assertIn('.accessibilityLabel("Trying again")', consumer)
        self.assertIn(".disabled(isRetrying)", consumer)
        self.assertEqual(consumer.count("content = .loading\n"), 8)
        self.assertEqual(
            consumer.count("content = .failed(productErrorMessage(error))"), 5)
        for message in (
            "You’re offline. Reconnect, then try again.",
            "Agent OS took too long to respond. Try again.",
            "Agent OS couldn’t be reached. Check the server and your network, then try again.",
            "This item is no longer available.",
            "Agent OS returned data this version of the app couldn’t read.",
        ):
            self.assertIn(message, consumer)
        for title in (
            "Work unavailable", "Builds unavailable", "Build unavailable",
            "Library unavailable",
        ):
            self.assertIn(f'ProductFailureView(title: "{title}"', consumer)

    def test_consumer_row_metadata_reflows_at_accessibility_sizes(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text("utf-8")
        for start, end in (
            ("private struct ProductWorkRow", "struct BuildsView"),
            ("private struct ProductBuildRow", "struct LibraryView"),
            ("private struct ProductKnowledgeRow", "private struct ProductKnowledgeDetailView"),
        ):
            row = consumer.split(start, 1)[1].split(end, 1)[0]
            self.assertIn("@Environment(\\.dynamicTypeSize)", row)
            self.assertIn("if typeSize.isAccessibilitySize", row)
            self.assertIn("VStack(alignment: .leading", row)
            self.assertIn(
                ".lineLimit(typeSize.isAccessibilitySize ? nil :", row)
        visual = consumer.split("private struct ProductVisualRow", 1)[1].split(
            "private struct ProductKnowledgeRow", 1
        )[0]
        self.assertIn("@Environment(\\.dynamicTypeSize)", visual)
        self.assertIn("if !typeSize.isAccessibilitySize", visual)
        self.assertGreaterEqual(
            visual.count(".lineLimit(typeSize.isAccessibilitySize ? nil : 3)"),
            2,
        )
        state = consumer.split("private struct ProductStateLabel", 1)[1]
        self.assertIn("HStack(spacing: 6)", state)
        self.assertIn("Text(label)", state)
        self.assertIn(".fixedSize(horizontal: true, vertical: false)", state)
        self.assertIn(".accessibilityLabel(label)", state)
        self.assertIn('case "note": "doc.text"', state)
        self.assertIn('case "building": "play.circle.fill"', state)
        self.assertIn('case "ready to review": "checkmark.circle"', state)
        self.assertIn('case "note", "stopped": DS.inkDim', state)
        self.assertIn('default: "questionmark.circle"', state)

    def test_operator_destinations_have_explicit_sheet_exit_controls(self):
        for name in ("BrainView.swift", "BacklogView.swift", "HistoryView.swift",
                     "WorkView.swift"):
            source = (IOS_ROOT / "Screens" / name).read_text("utf-8")
            self.assertIn("@Environment(\\.dismiss)", source, name)
            self.assertIn('Button("Done") { dismiss() }', source, name)
            self.assertIn(".cancellationAction", source, name)

    def test_operator_hub_drops_decorative_icons_at_accessibility_sizes(self):
        source = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text(
            "utf-8")
        hub = source.split("private struct OperatorHubView", 1)[1].split(
            "private enum OperatorDestination", 1)[0]
        self.assertIn("@Environment(\\.dynamicTypeSize) private var typeSize", hub)
        self.assertIn("if typeSize.isAccessibilitySize", hub)
        self.assertIn("Text(title)", hub)
        self.assertIn("Label(title, systemImage: symbol)", hub)

    def test_brain_results_read_as_conversation_not_receipt_metadata(self):
        source = (IOS_ROOT / "Screens" / "BrainView.swift").read_text("utf-8")
        row = source.split("private struct BrainTurnRow", 1)[1]
        self.assertIn("if showsResult, let result = entry.result", row)
        self.assertIn("private var showsResult: Bool", row)
        self.assertIn("private var showsStateLabel: Bool", row)
        self.assertIn("primaryText.range(of: state", row)
        self.assertNotIn('LabeledContent("Result", value: result)', row)

    def test_native_history_searches_loaded_settled_missions(self):
        source = (IOS_ROOT / "Screens" / "HistoryView.swift").read_text("utf-8")
        self.assertIn('@State private var query = ""', source)
        self.assertIn('.searchable(text: $query, prompt: "Search History")', source)
        self.assertIn("private var visibleHistory: [MissionSummary]", source)
        self.assertIn("ForEach(visibleHistory)", source)
        self.assertIn("ContentUnavailableView.search(text: query)", source)
        self.assertIn("paginationFooter", source)

    def test_intent_trace_names_acceptance_criteria_without_implying_success(self):
        source = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text("utf-8")
        self.assertIn('"No acceptance criteria recorded"', source)
        self.assertIn('Section("Acceptance criteria")', source)
        self.assertNotIn('Section("Accepted criteria")', source)
        self.assertIn('"\\(trace.criteria.count) acceptance "', source)
        self.assertNotIn('"\\(trace.criteria.count) accepted "', source)

    def test_legacy_operator_actions_use_native_title_case_and_symbols(self):
        decision = (IOS_ROOT / "Screens" / "DecisionCardView.swift").read_text(
            "utf-8")
        mission = (IOS_ROOT / "Screens" / "MissionDetailView.swift").read_text(
            "utf-8")
        settings = (IOS_ROOT / "Screens" / "SettingsView.swift").read_text(
            "utf-8")
        self.assertIn('Button("Override and Approve")', decision)
        self.assertIn('ActionButton(title: "Cancel Run"', mission)
        self.assertIn('Button("Keep Running", role: .cancel)', mission)
        self.assertIn('systemImage: presentation.systemImage', mission)
        self.assertNotIn('Text("open pull request")', mission)
        self.assertIn(
            'Label(repositoryNote, systemImage: "checkmark.circle.fill")',
            settings)
        self.assertIn(
            'Label(message, systemImage: "checkmark.circle.fill")', settings)

    def test_native_backlog_can_remove_an_idea_with_a_recorded_reason(self):
        backlog = (IOS_ROOT / "Screens" / "BacklogView.swift").read_text("utf-8")
        store = (IOS_ROOT / "Store" / "AppStore.swift").read_text("utf-8")
        self.assertIn('Button("Remove from Backlog"', backlog)
        self.assertIn('TextField("Reason", text: $retirementReason)', backlog)
        self.assertIn('"The idea leaves the active Backlog and remains in history."', backlog)
        self.assertIn("await store.retireIdea(idea.id, reason: reason)", backlog)
        self.assertIn("retirementError = message", backlog)
        self.assertIn("retireTarget = idea", backlog)
        self.assertIn("@State private var showRetirementConfirmation", backlog)
        self.assertIn("isPresented: $showRetirementConfirmation", backlog)
        self.assertIn("showRetirementConfirmation = true", backlog)
        self.assertIn("private struct RetireIdeaBody", store)
        self.assertIn('"backlog/\\(ideaID)/retire"', store)
        self.assertIn('showListNote("Planning started.")', backlog)
        harness = (REPO_ROOT / "tools" / "verify_work_browser.py").read_text(
            "utf-8")
        self.assertIn(
            '"--retire-result", choices=("success", "failure", "failure-once")',
            harness)
        self.assertIn('"operation": "retire_idea"', harness)
        self.assertIn('"status": "retired"', harness)
        project = (IOS_ROOT.parent / "project.yml").read_text("utf-8")
        ui_test = (IOS_ROOT.parent / "AgentOSUITests"
                   / "BacklogRetirementUITests.swift").read_text("utf-8")
        self.assertIn("type: bundle.ui-testing", project)
        self.assertIn("testCancelFailureAndRetryPreserveContext", ui_test)
        self.assertIn('XCTAssertFalse(remove.isEnabled)', ui_test)
        self.assertIn('XCTAssertEqual(reason.value as? String', ui_test)

    def test_operator_hub_pushes_destinations_in_one_navigation_hierarchy(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text("utf-8")
        hub = consumer.split("private struct OperatorHubView", 1)[1].split(
            "private struct ProductStateLabel", 1)[0]
        self.assertIn("NavigationStack(path: $path)", hub)
        self.assertIn("NavigationLink(value: value)", hub)
        self.assertIn(".navigationDestination(for: OperatorDestination.self)", hub)
        self.assertIn('Section("Monitor and guide")', hub)
        self.assertIn('Section("Plan and review")', hub)
        self.assertIn('Section("App")', hub)
        self.assertIn('row("History"', hub)
        self.assertNotIn('row("Mission History"', hub)
        self.assertIn("WorkView(", hub)
        self.assertIn("ownsNavigation: false", hub)
        self.assertIn("showsDismissButton: false", hub)
        self.assertIn("initialDecisionID: routedDecisionID", hub)
        self.assertIn("BrainView(showsDismissButton: false) { decisionID in", hub)
        self.assertIn("routedDecisionID = decisionID", hub)
        self.assertIn("path = [.operations]", hub)
        self.assertIn("BacklogView(ownsNavigation: false, showsDismissButton: false)", hub)
        self.assertIn("HistoryView(ownsNavigation: false, showsDismissButton: false)", hub)
        self.assertIn("SettingsView(showsDismissButton: false)", hub)
        self.assertNotIn(".sheet(item:", hub)

    def test_work_detail_does_not_repeat_projected_constraints(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text(
            "utf-8")
        detail = consumer.split("private struct ProductWorkDetailView", 1)[1]
        self.assertIn("representedSectionContent", detail)
        self.assertIn("standaloneConstraints", detail)
        self.assertIn("Self.workContentKey", detail)
        self.assertIn("if !standaloneConstraints.isEmpty", detail)
        self.assertIn('title: "Must stay true"', detail)
        self.assertIn("items: standaloneConstraints", detail)

    def test_default_base_url_is_the_hosted_core(self):
        # Owner ruling 2026-10-12: the app connects to the core by default.
        store = (IOS_ROOT / "Store" / "SettingsStore.swift").read_text("utf-8")
        self.assertIn(
            'static let defaultBaseURL = "https://agentos-core.example.ts.net"',
            store)
        self.assertNotIn("jammy", store)

    def test_first_run_is_a_focused_connection_flow(self):
        root = (IOS_ROOT / "App" / "RootTabView.swift").read_text("utf-8")
        settings = (IOS_ROOT / "Screens" / "SettingsView.swift").read_text(
            "utf-8")
        store = (IOS_ROOT / "Store" / "SettingsStore.swift").read_text("utf-8")
        self.assertIn("SettingsView(isFirstRun: true)", root)
        self.assertIn('isFirstRun ? "Connect to Agent OS" : "Settings"', settings)
        self.assertIn("if !isFirstRun { sectionTabs }", settings)
        self.assertIn(
            '"Enter the server address and agent token from your Mac.', settings)
        self.assertIn(
            "if isFirstRun && !typeSize.isAccessibilitySize", settings)
        self.assertIn(
            "isFirstRun && !typeSize.isAccessibilitySize ? 0 : grid.row",
            settings)
        self.assertIn("interactiveDismissDisabled(isFirstRun", settings)
        self.assertIn('title: isFirstRun ? "Connect"', settings)
        self.assertIn("connectionDraftIsComplete", settings)
        self.assertIn("if isFirstRun, case .ok = settings.connection", settings)
        self.assertIn("@FocusState private var focusedConnectionField", settings)
        self.assertIn(".submitLabel(.next)", settings)
        self.assertIn("focusedConnectionField = .agentToken", settings)
        self.assertIn(".submitLabel(isFirstRun ? .go : .done)", settings)
        self.assertIn("submitConnectionDraft()", settings)
        self.assertIn("if settings.isConfigured && !isFirstRun", settings)
        self.assertIn("baseURLString: urlDraft", settings)
        self.assertIn("token: tokenDraft", settings)
        self.assertIn("candidateBaseURL", store)
        self.assertIn("candidateToken", store)
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text(
            "utf-8")
        self.assertIn(".task(id: settings.connection)", consumer)

    def test_settings_section_picker_does_not_repeat_section_headings(self):
        settings = (IOS_ROOT / "Screens" / "SettingsView.swift").read_text(
            "utf-8")
        self.assertIn('.pickerStyle(.segmented)', settings)
        self.assertIn('.pickerStyle(.menu)', settings)
        self.assertNotIn('Text("Settings section")', settings)
        self.assertIn("if !typeSize.isAccessibilitySize", settings)
        control_label = settings.split(
            "private func controlLabel", 1)[1].split(
                "private func stringBinding", 1)[0]
        self.assertIn(".font(.body.weight(.semibold))", control_label)
        self.assertIn(
            ".lineLimit(typeSize.isAccessibilitySize ? nil : 1)",
            control_label)
        self.assertNotIn("minimumScaleFactor", control_label)
        self.assertNotIn('SectionHeader(title: "connection")', settings)
        self.assertNotIn('SectionHeader(title: title)', settings)
        self.assertIn('policyOptionLabel(entry.value.display)', settings)
        self.assertIn('.capitalized', settings)
        self.assertIn('"chevron.down" : "chevron.right"', settings)
        self.assertIn(
            '.accessibilityValue(showRepositoryLinker ? "Expanded" : "Collapsed")',
            settings)
        self.assertIn(
            '.accessibilityHint("Shows repositories available to link")',
            settings)

    def test_native_backlog_new_idea_is_a_focused_sheet(self):
        source = (IOS_ROOT / "Screens" / "BacklogView.swift").read_text("utf-8")
        self.assertIn('string(forKey: "agentos-new-idea")', source)
        self.assertIn('.sheet(isPresented: $showCapture)', source)
        self.assertIn('.navigationTitle("New Idea")', source)
        self.assertIn('Button("Cancel") { showCapture = false }', source)
        self.assertIn('Button("Add")', source)
        self.assertIn('Form {', source)
        self.assertIn('Text("Idea")', source)
        self.assertIn('"Describe what Agent OS should consider"', source)
        self.assertIn("typeSize.isAccessibilitySize ? 3...6 : 5...10", source)
        self.assertIn('"You can plan now or later."', source)
        self.assertIn('Section("Project")', source)
        self.assertIn('LabeledContent("Repository")', source)
        self.assertIn('TextField("Tags (optional)"', source)
        self.assertIn('"Planning options", isExpanded:', source)
        self.assertIn('forKey: "agentos-planning-options"', source)
        self.assertIn('Button("Add and Start Planning")', source)
        self.assertNotIn('SectionHeader(title: "capture")', source)
        self.assertNotIn('ActionButton(title: "queue"', source)
        self.assertNotIn('ActionButton(title: "plan now"', source)
        self.assertIn('.navigationTitle("Backlog")', source)
        self.assertIn('.accessibilityLabel("Add idea")', source)
        self.assertNotIn('.sheet(item: $detailTarget)', source)
        self.assertIn('.navigationDestination(', source)
        self.assertIn('Image(systemName: "chevron.right")', source)
        self.assertNotIn('Button("Done") { detailTarget = nil }', source)
        self.assertIn('.accessibilityHint("Opens the complete idea and planning action")', source)
        self.assertIn('Label("Plan Idea", systemImage: "sparkles")', source)
        self.assertIn('.textSelection(.enabled)', source)
        detail = source[source.index("private func ideaDetail"):
                        source.index("private func meta")]
        self.assertNotIn('Section("Idea")', detail)
        self.assertIn('forKey: "agentos-backlog-detail"', source)
        self.assertNotIn('ActionButton(title: "Plan idea"', source)

    def test_operator_operations_uses_consistent_standard_toolbar_roles(self):
        source = (IOS_ROOT / "Screens" / "WorkView.swift").read_text("utf-8")
        self.assertIn('.navigationTitle("Operations")', source)
        self.assertIn('.navigationBarTitleDisplayMode(.large)', source)
        self.assertIn('ToolbarItemGroup(placement: .topBarTrailing)', source)
        self.assertNotIn('ToolbarItem(placement: .topBarLeading)', source)
        self.assertIn("actionFirst: true", source)

    def test_event_stream_failure_uses_recovery_copy_not_transport_jargon(self):
        store = (IOS_ROOT / "Store" / "AppStore.swift").read_text("utf-8")
        self.assertIn(
            '"Live updates are unavailable. Pull to refresh."', store)
        self.assertNotIn('message: "event stream:', store)
        self.assertIn("lastError?.message == Self.liveUpdatesUnavailable", store)

    def test_history_rows_prioritize_human_title_and_displayed_state(self):
        source = (IOS_ROOT / "Screens" / "HistoryView.swift").read_text(
            "utf-8")
        self.assertIn("mission.renderedState", source)
        self.assertIn("mission.repository?.root", source)
        self.assertIn(
            ".lineLimit(typeSize.isAccessibilitySize ? nil : 2)", source)
        self.assertIn('Image(systemName: "chevron.right")', source)
        self.assertNotIn("mission.missionId.prefix", source)
        self.assertNotIn("missionCountSummary", source)

    def test_library_omits_empty_categories_when_content_exists(self):
        source = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text(
            "utf-8")
        self.assertIn('"Library is empty"', source)
        self.assertIn("if !visuals.isEmpty", source)
        self.assertIn("if !knowledge.isEmpty", source)
        self.assertNotIn('Text("No accepted Visuals yet.")', source)
        self.assertNotIn('Text("No durable Knowledge yet.")', source)

    def test_native_work_creation_is_a_focused_idempotent_sheet(self):
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text("utf-8")
        work = consumer.split("struct ConsumerWorkView", 1)[1].split(
            "private struct ProductWorkDetailView", 1)[0]
        create = consumer.split("private struct ProductWorkCreateView", 1)[1].split(
            "private struct ProductWorkDetailView", 1)[0]
        settings = (IOS_ROOT / "Screens" / "SettingsView.swift").read_text("utf-8")
        self.assertIn('Image(systemName: "plus")', work)
        self.assertIn('Button("Add Work") { showCreateWork = true }', work)
        self.assertIn('.accessibilityLabel("Add Work")', work)
        self.assertIn('.sheet(isPresented: $showCreateWork)', work)
        self.assertIn('string(forKey: "agentos-new-work")', work)
        self.assertIn('forKey: "agentos-new-work-draft"', create)
        self.assertIn('forKey: "agentos-new-work-repository"', create)
        self.assertIn('forKey: "agentos-submit-new-work"', create)
        self.assertIn('Button("Cancel") { dismiss() }', create)
        self.assertIn('Button("Add")', create)
        self.assertIn('TextField(', create)
        self.assertIn('Picker("Repository"', create)
        self.assertIn("interactiveDismissDisabled(isSaving)", create)
        self.assertIn("idempotencyKey: idempotencyKey", create)
        self.assertIn("await onCreated(created)", create)
        self.assertIn("errorMessage = productErrorMessage(error)", create)
        self.assertIn("resetRetryIdentity()", create)
        self.assertIn('ProgressView("Loading repositories…")', create)
        self.assertIn('Button("Try Again")', create)
        self.assertIn('Button("Link a Repository")', create)
        self.assertIn('SettingsView(startOnRepositories: settings.isConfigured)', create)
        self.assertIn('forKey: "agentos-new-work-settings"', create)
        self.assertIn('forKey: "agentos-prove-repository-link"', settings)
        self.assertIn("store.hasLoadedRepositories", create)
        self.assertIn("store.repositoryRegistryError", create)
        self.assertIn(".onChange(of: repositories)", create)
        self.assertIn('post(\n            "work"', consumer)
        self.assertNotIn("ProductWorkCreateView {", consumer.split(
            "private var compactCollection", 1)[1].split(
                "private var regularCollection", 1)[0])

    def test_empty_backlog_uses_a_direct_primary_action(self):
        source = (IOS_ROOT / "Screens" / "BacklogView.swift").read_text("utf-8")
        self.assertIn('Label("No ideas yet", systemImage: "lightbulb")', source)
        self.assertIn('Button("Add Idea") { showCapture = true }', source)
        self.assertIn("ContentUnavailableView.search(text: query)", source)
        self.assertNotIn("No ideas yet. Use Add to capture one.", source)


class CanvasRevisionFixtureTest(unittest.TestCase):
    """Drives tests.canvas_revision_fixture's Runtime without a socket."""

    def setUp(self):
        from tests import canvas_revision_fixture
        from tools import verify_work_browser
        self.runtime = canvas_revision_fixture.Runtime(
            verify_work_browser.FixtureConfig())

    def test_every_revision_carries_canvas_fields(self):
        work = self.runtime.work
        self.assertEqual(work["revision"]["number"], 1)
        self.assertIsNone(
            work["content"]["canvas_changes"]["previous_revision_number"])
        self.assertIs(work["canvas_undo_available"], False)
        draft = self.runtime.next_revision(draft="Which backfill first?")
        self.assertEqual(draft["content"]["canvas_changes"], {
            "previous_revision_number": 1,
            "moved": [], "added": [], "removed": [], "annotated": []})
        self.assertIs(draft["canvas_undo_available"], False)

    def test_seeded_history_changes_one_section_of_each_kind(self):
        first = self.runtime.seed_history()
        self.assertIs(first, self.runtime.work)
        work = self.runtime.work
        self.assertEqual(work["revision"]["number"], 2)
        self.assertEqual(work["content"]["canvas_changes"], {
            "previous_revision_number": 1,
            "moved": ["section-2"], "added": ["section-5"],
            "removed": ["section-4"], "annotated": ["section-3"]})
        self.assertIs(work["canvas_undo_available"], True)
        headings = [section["heading"] for section in work["content"]["sections"]]
        self.assertEqual(headings[2:], [
            "What must stay true", "How we’ll know", "Open questions", "Risks"])

    def test_undo_restores_previous_canvas_as_a_new_revision(self):
        self.runtime.seed_history()
        first_canvas = self.runtime.previous_work["content"]["canvas"]
        restored = self.runtime.undo_canvas()
        self.assertEqual(restored["revision"]["number"], 3)
        self.assertEqual(restored["revision"]["digest"], "digest-work-3")
        self.assertEqual(restored["content"]["canvas"], first_canvas)
        self.assertIs(restored["canvas_undo_available"], False)
        self.assertEqual(restored["content"]["canvas_changes"], {
            "previous_revision_number": 2,
            "moved": ["section-2"], "added": ["section-4"],
            "removed": ["section-5"], "annotated": ["section-3"]})
        self.assertIsNone(self.runtime.undo_canvas())
        self.assertEqual(self.runtime.work["revision"]["number"], 3)

    def test_handler_routes_undo_and_falls_back_to_suggestion_undo(self):
        from tests import canvas_revision_fixture
        handler = canvas_revision_fixture.Handler.__new__(
            canvas_revision_fixture.Handler)
        sent = []
        server = type("Server", (), {})()
        server.runtime = self.runtime
        server.config = self.runtime.config
        handler.server = server
        handler._json = lambda value, status=200: sent.append((status, value))
        self.runtime.seed_history()
        handler._undo({"base_revision_digest": "digest-work-1"})
        self.assertEqual(sent[-1][0], 409)
        self.assertEqual(sent[-1][1]["error"], "work.revision_conflict")
        handler._undo({"base_revision_digest": "digest-work-2"})
        self.assertEqual(sent[-1][0], 200)
        self.assertEqual(sent[-1][1]["revision"]["number"], 3)
        self.assertIs(sent[-1][1]["canvas_undo_available"], False)
        handler._undo({"base_revision_digest": "digest-work-3"})
        self.assertEqual(sent[-1], (409, {"error": "work.undo_unavailable"}))
        self.assertEqual(self.runtime.work["revision"]["number"], 3)
        self.runtime.requests.append({"operation": "accept_suggestion"})
        handler._next_revision(accepted=[{"id": "S-WORK-1"}], undo_available=True)
        self.assertIs(self.runtime.work["canvas_undo_available"], False)
        self.runtime.requests.append({"operation": "revise"})
        handler._next_revision(canvas={"view": "canvas", "items": []})
        self.assertIs(self.runtime.work["canvas_undo_available"], True)


if __name__ == "__main__":
    unittest.main()
