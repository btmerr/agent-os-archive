#!/usr/bin/env python3
"""Vendor engine-CLI --help output into corpus/clis/ verbatim.

Assumed CLI contracts are the repository's top failure cluster: flags move
between versions and subcommands accept different flag sets than their
parents (`codex exec resume` rejected exec-level flags placed after the
subcommand and killed the first production resume, 2026-07-30). The corpus
therefore carries the REAL --help text of every engine CLI, refreshed by
this tool, so agents consult vendored fact instead of trained recollection.

    python3 tools/vendor_cli_docs.py            # refresh all entries
    python3 tools/vendor_cli_docs.py --check    # exit 3 if any drifted
    python3 tools/vendor_cli_docs.py --image <ref>  # capture worker-image CLIs
    python3 tools/vendor_cli_docs.py --hosts jammy jamburgr
        # refresh (or --check) then append a version-skew table

--check is cron/hygiene-friendly: it regenerates in memory and compares,
so the 6-hourly audit can flag drift without writing.

Binary resolution is environment-independent for re-captures: each CLI is
resolved in priority order (1) the binary recorded in the existing
vendored file's front matter, (2) AGENTOS_<NAME>_BIN when set, (3) PATH
only as a fallback when no prior record exists. The chosen source is
written into the capture so regenerate and --check agree in a bare env.
Image captures use Docker with networking disabled and record the in-image
version and image reference. Engines absent from the image are left untouched.
Without --image, image-pinned captures are skipped, including in --check.
--image and --hosts are mutually exclusive.

TOOLS lists the exact help surfaces the engine adapters drive (plus a few
adjacent parent/subcommand pages). tests/test_cli_conformance.py asserts
adapter long flags appear in the corresponding vendored markdown.
"""

from __future__ import annotations

import sys

# Direct execution puts tools/operator.py ahead of the stdlib operator module.
if __name__ == "__main__":
    sys.path.pop(0)

import argparse
import ast
import datetime
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Iterable, Sequence

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "corpus" / "clis"
HOME = Path.home()

# Help surfaces to vendor. Keys become corpus/clis/<name>.md.
# Adapter-driven surfaces (conformance targets):
#   codex  — CodexAdapter: `codex exec` + `codex exec resume`
#   grok   — GrokAdapter headless: top-level flags (--output-format, …)
#   kimi   — KimiAdapter non-interactive run: top-level -p / --output-format
#   muse   — Muse Code headless: `muse exec` (--json, --prompt-file, …)
#   opencode — OpenCode adapter surface: `opencode --help` + `opencode run --help`
TOOLS: dict[str, list[list[str]]] = {
    "codex": [
        ["codex", "--help"],
        ["codex", "exec", "--help"],
        ["codex", "exec", "resume", "--help"],
    ],
    "claude": [["claude", "--help"]],
    # GrokAdapter headless surface (top-level; not `agent headless`, which is
    # a different WebSocket-relay mode the adapter does not use).
    # Resolved dynamically: recorded binary wins; else AGENTOS_GROK_BIN; else PATH.
    "grok": [["grok", "--help"]],
    # KimiAdapter run/prompt surface (top-level -p; no separate `run` subcommand).
    "kimi": [[str(HOME / ".kimi-code/bin/kimi"), "--help"]],
    "gh": [["gh", "--help"], ["gh", "pr", "--help"]],
    # Muse Code headless surface (`muse exec`, not the interactive TUI or
    # `muse resume`). Default binary `muse` resolves on PATH; installed at
    # ~/.local/bin/muse. Override with AGENTOS_MUSE_BIN.
    "muse": [["muse", "--help"], ["muse", "exec", "--help"]],
    # OpenCode adapter surface (`opencode --pure run`, not the TUI).
    # Resolved through the shared contract: recorded binary, AGENTOS_OPENCODE_BIN,
    # PATH, then the basename fallback. Override with AGENTOS_OPENCODE_BIN.
    "opencode": [
        ["opencode", "--help"],
        ["opencode", "run", "--help"],
    ],
}

# Binaries whose --version is compared in --hosts skew reports. Local path is
# taken from TOOLS when present; remote probes use the basename on PATH.
VERSION_BINARIES: dict[str, str] = {
    "codex": "codex",
    "claude": "claude",
    "grok": "grok",
    "kimi": str(HOME / ".kimi-code/bin/kimi"),
    "gh": "gh",
    "muse": "muse",
    "opencode": "opencode",
}

# Provenance labels written into capture front matter (binary_source:).
SOURCE_RECORDED = "recorded"
SOURCE_ENV = "env"
SOURCE_PATH = "path"

Runner = Callable[[Sequence[str]], str]


def env_bin_key(name: str) -> str:
    """Return the AGENTOS_<NAME>_BIN override key for a tool."""
    return f"AGENTOS_{name.upper()}_BIN"


def resolve_binary(
    name: str,
    default: str,
    *,
    existing_text: str | None = None,
) -> tuple[str, str]:
    """Resolve a CLI binary and its provenance.

    Priority:
      1. ``binary:`` recorded in the existing vendored front matter
      2. ``AGENTOS_<NAME>_BIN`` when set in the environment
      3. The adapter's fixed candidate paths, when the tool declares them
      4. PATH lookup of the default basename (fallback when no prior record)

    Returns ``(binary_path, source)`` where source is one of
    ``recorded`` / ``env`` / ``path``.
    """
    if existing_text:
        recorded = _recorded_binary(existing_text)
        if recorded:
            return recorded, SOURCE_RECORDED

    configured = os.environ.get(env_bin_key(name))
    if configured:
        return str(Path(configured).expanduser()), SOURCE_ENV

    if name == "opencode":
        for candidate in opencode_candidate_paths():
            if candidate.is_file():
                return candidate.resolve().as_posix(), SOURCE_PATH

    basename = Path(default).name
    found = shutil.which(basename)
    if found:
        return found, SOURCE_PATH

    # Last resort: keep the template default (may be an absolute install path).
    if default.startswith("~"):
        return str(Path(default).expanduser()), SOURCE_PATH
    return default, SOURCE_PATH


def apply_binary(commands: list[list[str]], binary: str) -> list[list[str]]:
    """Return a copy of command surfaces with argv[0] set to ``binary``."""
    resolved = [list(argv) for argv in commands]
    for argv in resolved:
        if argv:
            argv[0] = binary
    return resolved


def grok_binary() -> str:
    """Return the Grok binary missions select, or the binary on PATH."""
    binary, _source = resolve_binary("grok", "grok")
    return binary


def opencode_candidate_paths() -> tuple[Path, ...]:
    """Read the adapter's literal candidate contract without importing it."""
    source = REPO / "agentos" / "runner" / "opencode.py"
    module = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    for statement in module.body:
        if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
            continue
        targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
        if not any(isinstance(target, ast.Name) and
                   target.id == "OPENCODE_EXECUTABLE_CANDIDATES"
                   for target in targets):
            continue
        value = ast.literal_eval(statement.value)
        return tuple(Path(candidate).expanduser() for candidate in value)
    raise RuntimeError("OpenCode executable candidate contract is missing")


def tool_commands() -> dict[str, list[list[str]]]:
    """Return help commands with environment-selected binaries resolved.

    Does not consult existing vendored files (no recorded-binary step).
    Only tools with ``AGENTOS_<NAME>_BIN`` set (and grok's historical PATH
    fallback) rewrite argv[0] to an absolute path — other tools keep the
    template token so legacy unpinned captures still --check clean.
    Regeneration goes through ``resolve_binary`` with the file body so a
    recorded pin wins over PATH / env.
    """
    commands: dict[str, list[list[str]]] = {
        name: [list(argv) for argv in surfaces]
        for name, surfaces in TOOLS.items()
    }
    for name, surfaces in commands.items():
        configured = os.environ.get(env_bin_key(name))
        if configured:
            commands[name] = apply_binary(
                surfaces, str(Path(configured).expanduser()),
            )
        elif name == "grok":
            commands[name] = apply_binary(surfaces, grok_binary())
        elif name == "opencode":
            binary, _source = resolve_binary(name, surfaces[0][0])
            commands[name] = apply_binary(surfaces, binary)
    return commands


def version_binaries() -> dict[str, str]:
    """Return local version probes aligned with the help-capture binaries."""
    binaries = dict(VERSION_BINARIES)
    binaries["grok"] = grok_binary()
    binaries["opencode"], _source = resolve_binary(
        "opencode", VERSION_BINARIES["opencode"],
    )
    return binaries


def _default_runner(
    argv: Sequence[str], *, timeout: float = 30, check: bool = False,
) -> str:
    """Run argv locally; return combined stdout/stderr text.

    Color is forced off (and stray ANSI escapes stripped) so the vendored
    body is byte-stable across environments — a color-enabled capture once
    made --check report permanent gh drift.
    """
    out = subprocess.run(
        list(argv), capture_output=True, text=True, timeout=timeout, check=check,
        env={**os.environ, "NO_COLOR": "1", "CLICOLOR": "0",
             "CLICOLOR_FORCE": "0", "TERM": "dumb"},
    )
    text = (out.stdout or out.stderr or "").strip()
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    return "\n".join(line.rstrip() for line in text.splitlines())


def _first_line(text: str, *, limit: int = 80) -> str:
    lines = (text or "").strip().splitlines()
    if not lines:
        return ""
    return lines[0][:limit]


def probe_version(
    binary: str,
    *,
    host: str | None = None,
    runner: Runner | None = None,
) -> str:
    """Return the first line of `binary --version` (optionally via ssh host).

    ``runner`` is injectable so unit tests never open a real ssh session.
    Remote probes use the basename so host PATH resolves the tool.
    """
    run = runner or _default_runner
    if host:
        argv = ["ssh", host, "--", Path(binary).name, "--version"]
    else:
        argv = [binary, "--version"]
    try:
        return _first_line(run(argv)) or "empty version output"
    except Exception as exc:  # noqa: BLE001 — report any probe failure
        return f"probe failed: {exc}"


def version_skew_table(
    hosts: Sequence[str],
    *,
    binaries: dict[str, str] | None = None,
    runner: Runner | None = None,
) -> str:
    """Build a plain-text version-skew table for local + named ssh hosts.

    Columns: tool | local | <host1> | <host2> | …
    Never opens ssh itself when ``runner`` is supplied.
    """
    if not hosts:
        return "version skew: no hosts given\n"
    bins = binaries or version_binaries()
    locations = ["local", *list(hosts)]
    # Collect cells[tool][location] = version
    cells: dict[str, dict[str, str]] = {}
    for name, binary in bins.items():
        cells[name] = {
            "local": probe_version(binary, runner=runner),
        }
        for host in hosts:
            cells[name][host] = probe_version(
                binary, host=host, runner=runner,
            )

    headers = ["tool", *locations]
    # Column widths from header + cell content (bounded).
    widths = {h: len(h) for h in headers}
    for name, row in cells.items():
        widths["tool"] = max(widths["tool"], len(name))
        for loc in locations:
            widths[loc] = max(widths[loc], len(row.get(loc, "")))

    def fmt_row(values: Iterable[str]) -> str:
        parts = []
        for header, value in zip(headers, values):
            parts.append(value.ljust(widths[header]))
        return "  ".join(parts)

    lines = [
        "CLI version skew (local vs --hosts)",
        fmt_row(headers),
        fmt_row(["-" * widths[h] for h in headers]),
    ]
    for name in bins:
        row = cells[name]
        lines.append(fmt_row([name] + [row[loc] for loc in locations]))
    # Highlight mismatches between local and any host.
    drifts: list[str] = []
    for name, row in cells.items():
        local = row["local"]
        for host in hosts:
            remote = row[host]
            if (
                local
                and remote
                and not local.startswith("probe failed")
                and not remote.startswith("probe failed")
                and local != remote
            ):
                drifts.append(f"  {name}: local={local!r} {host}={remote!r}")
    if drifts:
        lines.append("")
        lines.append("skew detected:")
        lines.extend(drifts)
    else:
        lines.append("")
        lines.append("no version skew among successful probes")
    return "\n".join(lines) + "\n"


def render(
    name: str,
    commands: list[list[str]],
    *,
    binary_source: str | None = None,
    record_binary: bool | None = None,
    runner: Runner | None = None,
) -> str:
    run = runner or _default_runner
    try:
        version = _first_line(run([commands[0][0], "--version"])) or "version probe failed"
    except Exception:
        version = "version probe failed"
    sections = []
    for argv in commands:
        try:
            text = run(argv)
            sections.append(f"## `{' '.join(argv)}`\n\n```\n{text}\n```")
        except Exception as exc:
            sections.append(f"## `{' '.join(argv)}`\n\nprobe failed: {exc}")
    today = datetime.date.today().isoformat()
    binary = commands[0][0] if commands and commands[0] else name
    # Default: record binary when provenance is known (regenerate) or for
    # grok (historical pin field). Explicit record_binary overrides.
    if record_binary is None:
        record_binary = binary_source is not None or name == "grok"
    if record_binary:
        source_line = (
            f"binary_source: {binary_source}\n" if binary_source else ""
        )
        binary_block = f"binary: {binary}\n{source_line}"
    else:
        binary_block = ""
    return (f"---\nsource: local CLI --help output (vendored verbatim)\n"
            f"fetched: {today}\nreverify: 14\n{binary_block}"
            f"version: {version}\n---\n\n"
            f"# {name} CLI — vendored help (authoritative for flag shapes)\n\n"
            "Vendored because assumed CLI contracts are the top failure "
            "cluster (resume-argv incident 2026-07-30). Regenerate with "
            "`python3 tools/vendor_cli_docs.py` after any CLI update.\n\n"
            + "\n\n".join(sections) + "\n")


def _body_without_fetched(text: str) -> str:
    """Drift ignores the daily fetched: stamp."""
    return "\n".join(
        line for line in text.splitlines() if not line.startswith("fetched:")
    )


def _front_matter_value(text: str, key: str) -> str | None:
    """Return a YAML front-matter value for ``key``, or None."""
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        return None
    for line in lines[1:]:
        if line == "---":
            break
        found_key, separator, value = line.partition(":")
        if separator and found_key == key and value.strip():
            return value.strip()
    return None


def _recorded_binary(text: str) -> str | None:
    """Return a binary recorded in the document's YAML front matter."""
    return _front_matter_value(text, "binary")


def _check_commands(commands: list[list[str]], vendored: str) -> list[list[str]]:
    """Resolve check commands against the binary used for the capture.

    Kept for direct callers; ``main`` uses ``resolve_binary`` so regenerate
    and --check share one priority order when a pin is present.
    """
    binary = _recorded_binary(vendored)
    if binary:
        return apply_binary(commands, binary)
    return [list(argv) for argv in commands]


def vendor_image(image: str, *, check: bool, runner: Runner | None = None) -> int:
    """Capture image CLIs through Docker; failed version probes mean absent."""
    def image_run(argv: Sequence[str]) -> str:
        command = [
            "docker", "run", "--rm", "--network", "none", "--entrypoint",
            Path(argv[0]).name, image, *argv[1:],
        ]
        if runner is not None:
            return runner(command)
        return _default_runner(command, check=True)

    drifted = []
    for name, surfaces in TOOLS.items():
        commands = apply_binary(surfaces, Path(surfaces[0][0]).name)
        try:
            version = image_run([commands[0][0], "--version"])
        except Exception:
            print(f"skipping {name}: absent from image {image}")
            continue

        def capture_run(argv: Sequence[str]) -> str:
            return version if argv[1:] == ["--version"] else image_run(argv)

        fresh = render(
            name, commands, binary_source=f"image {image}", runner=capture_run,
        )
        target = OUT / f"{name}.md"
        if check:
            existing = target.read_text(encoding="utf-8") if target.exists() else ""
            if _body_without_fetched(existing) != _body_without_fetched(fresh):
                drifted.append(name)
        else:
            target.write_text(fresh, encoding="utf-8")
            print(f"vendored {name}")
    if drifted:
        print(f"CLI docs drifted: {', '.join(drifted)} — run "
              f"python3 tools/vendor_cli_docs.py --image {image}")
        return 3
    if check:
        print("cli docs current")
    return 0


def main(argv: Sequence[str] | None = None, *, runner: Runner | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check", action="store_true",
        help="compare only; exit 3 on drift, write nothing",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--hosts", nargs="+", metavar="HOST",
        help="ssh host names; append a version-skew table to stdout",
    )
    source.add_argument(
        "--image", metavar="REF",
        help="capture CLIs from a worker image via Docker instead of local binaries",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    OUT.mkdir(parents=True, exist_ok=True)
    if args.image:
        return vendor_image(args.image, check=args.check, runner=runner)
    drifted = []
    # Iterate tool_commands() so callers (and tests) can narrow the tool set
    # by patching it; each entry is then re-resolved with the full priority
    # (recorded → env → PATH) against any existing capture.
    for name, surfaces in tool_commands().items():
        target = OUT / f"{name}.md"
        existing = (
            target.read_text(encoding="utf-8") if target.exists() else None
        )
        if (_front_matter_value(existing or "", "binary_source") or "").startswith("image "):
            print(f"skipping {name}: image-pinned capture (use --image)")
            continue
        template = TOOLS.get(name, surfaces)
        default = template[0][0] if template and template[0] else name
        base_surfaces = template if name in TOOLS else surfaces

        if args.check:
            if existing is None:
                drifted.append(name)
                continue
            binary, source = resolve_binary(
                name, default, existing_text=existing,
            )
            # When nothing is pinned, keep tool_commands surfaces (short names
            # / env pins) so legacy unpinned captures stay comparison-stable.
            if _recorded_binary(existing) is not None:
                commands = apply_binary(base_surfaces, binary)
            else:
                commands = [list(argv) for argv in surfaces]
                source = (
                    SOURCE_ENV
                    if os.environ.get(env_bin_key(name))
                    else SOURCE_PATH
                )
            # Preserve front-matter shape for captures that predate
            # binary_source / universal binary: so --check stays green
            # until the next refresh. Once a capture already carries a
            # binary_source, compare against ITS recorded value rather than
            # a freshly resolved one: resolve_binary always reports
            # "recorded" once a `binary:` line exists, so re-deriving here
            # would flag the tool as permanently drifted the run right
            # after any capture that pinned via env/path for the first time.
            had_binary = _recorded_binary(existing) is not None
            had_source = _front_matter_value(existing, "binary_source") is not None
            emit_source = (
                _front_matter_value(existing, "binary_source")
                if had_source else None
            )
            fresh = render(
                name,
                commands,
                binary_source=emit_source,
                record_binary=had_binary or name == "grok",
                runner=runner,
            )
            if _body_without_fetched(existing) != _body_without_fetched(fresh):
                drifted.append(name)
            continue

        binary, source = resolve_binary(
            name, default, existing_text=existing,
        )
        commands = apply_binary(base_surfaces, binary)
        fresh = render(
            name, commands, binary_source=source, runner=runner,
        )
        target.write_text(fresh, encoding="utf-8")
        print(f"vendored {name}")
    if args.check:
        if drifted:
            print(f"CLI docs drifted: {', '.join(drifted)} — run "
                  "python3 tools/vendor_cli_docs.py")
            if args.hosts:
                print(version_skew_table(args.hosts, runner=runner), end="")
            return 3
        print("cli docs current")
    if args.hosts:
        print(version_skew_table(args.hosts, runner=runner), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
