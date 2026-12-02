"""Contained browser capture at the reviewed Build boundary.

Repositories opt in with ``.agentos/visual-capture.json``.  The project preview
server and Chromium run under the verification Seatbelt profile: candidate
files are read-only, host-user files are unreadable, writes are scratch-only,
and network access is loopback-only.  Capture is evidence, never a delivery
gate; a failure appends a bounded Receipt and leaves the Build state unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
from typing import Callable, Mapping
from urllib.parse import urlsplit

from .bundles import is_binding_review
from .flight_recorder import redact
from .ids import content_digest
from .runner.verify import VerificationRunner
from .visual_history import MAX_PREVIEW_BYTES, VisualHistory


CONTRACT_VERSION = 1
MANIFEST_PATH = Path(".agentos/visual-capture.json")
MAX_MANIFEST_BYTES = 64_000
MAX_TARGETS = 6
MAX_RESULT_BYTES = 128_000
MAX_TEXT_RESULT_BYTES = 700_000
_TARGET_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")


class VisualCaptureError(RuntimeError):
    def __init__(self, code: str, detail: object = None) -> None:
        self.code, self.detail = code, detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


def _bounded_detail(value: object, limit: int = 1000) -> str:
    return redact(str(value or "")).strip()[:limit]


def _bounded_tail(value: object, limit: int = 3000) -> str:
    """Keep the actionable end of subprocess diagnostics, still redacted."""
    return redact(str(value or "")).strip()[-limit:]


def _argv(value: object) -> list[str]:
    if (not isinstance(value, list) or not value or len(value) > 32
            or not all(isinstance(part, str) and 0 < len(part) <= 500
                       for part in value)):
        raise VisualCaptureError(
            "visual_capture.manifest_invalid",
            "server.command must be a non-empty bounded argv array",
        )
    for part in value:
        remainder = part.replace("{port}", "")
        if "{" in remainder or "}" in remainder:
            raise VisualCaptureError(
                "visual_capture.manifest_invalid",
                "server.command supports only the {port} placeholder",
            )
    return list(value)


def _relative_directory(value: object) -> str:
    clean = str(value or ".").strip() or "."
    path = PurePosixPath(clean)
    if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
        raise VisualCaptureError(
            "visual_capture.manifest_invalid",
            "server.cwd must stay inside the repository and outside .git",
        )
    return path.as_posix()


def _route(value: object, *, field: str) -> str:
    clean = str(value or "/").strip() or "/"
    parsed = urlsplit(clean)
    if (parsed.scheme or parsed.netloc or not clean.startswith("/")
            or len(clean) > 1000):
        raise VisualCaptureError(
            "visual_capture.manifest_invalid",
            f"{field} must be a repository-local absolute route",
        )
    return clean


def load_capture_manifest(repository_root: Path) -> dict | None:
    """Read and strictly normalize one repository-owned capture declaration."""
    root = Path(repository_root).resolve()
    path = root / MANIFEST_PATH
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise VisualCaptureError(
            "visual_capture.manifest_invalid", "manifest must be a regular file")
    try:
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            raise VisualCaptureError(
                "visual_capture.manifest_invalid", "manifest is too large")
        raw = json.loads(path.read_text(encoding="utf-8"))
    except VisualCaptureError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise VisualCaptureError(
            "visual_capture.manifest_invalid", _bounded_detail(exc)) from exc
    if not isinstance(raw, dict) or set(raw) - {
            "contract_version", "server", "targets"}:
        raise VisualCaptureError(
            "visual_capture.manifest_invalid", "unknown top-level field")
    if raw.get("contract_version") != CONTRACT_VERSION:
        raise VisualCaptureError(
            "visual_capture.manifest_invalid", "contract_version must be 1")
    server = raw.get("server")
    if (not isinstance(server, dict) or set(server) - {
            "command", "cwd", "ready_path", "timeout_seconds"}):
        raise VisualCaptureError(
            "visual_capture.manifest_invalid", "server is invalid")
    try:
        timeout = float(server.get("timeout_seconds", 30))
    except (TypeError, ValueError):
        timeout = 0
    if not 5 <= timeout <= 60:
        raise VisualCaptureError(
            "visual_capture.manifest_invalid",
            "server.timeout_seconds must be between 5 and 60",
        )
    targets = raw.get("targets")
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_TARGETS:
        raise VisualCaptureError(
            "visual_capture.manifest_invalid",
            f"targets must contain 1..{MAX_TARGETS} captures",
        )
    normalized_targets = []
    seen: set[str] = set()
    for target in targets:
        if (not isinstance(target, dict) or set(target) - {
                "id", "title", "path", "viewport", "wait_for",
                "wait_after_ms", "full_page", "color_scheme",
                "reduced_motion"}):
            raise VisualCaptureError(
                "visual_capture.manifest_invalid", "target is invalid")
        target_id = str(target.get("id") or "")
        if not _TARGET_ID.fullmatch(target_id) or target_id in seen:
            raise VisualCaptureError(
                "visual_capture.manifest_invalid",
                "target ids must be unique safe identifiers",
            )
        seen.add(target_id)
        viewport = target.get("viewport")
        viewport = viewport if isinstance(viewport, dict) else {}
        try:
            width = int(viewport.get("width", 1440))
            height = int(viewport.get("height", 900))
            wait_after = int(target.get("wait_after_ms", 0))
        except (TypeError, ValueError):
            width = height = wait_after = 0
        if (not 320 <= width <= 3840 or not 320 <= height <= 3840
                or not 0 <= wait_after <= 5000):
            raise VisualCaptureError(
                "visual_capture.manifest_invalid", "target geometry is invalid")
        wait_for = str(target.get("wait_for") or "body").strip()
        if not wait_for or len(wait_for) > 500:
            raise VisualCaptureError(
                "visual_capture.manifest_invalid", "wait_for is invalid")
        color_scheme = str(target.get("color_scheme") or "light")
        reduced_motion = str(target.get("reduced_motion") or "reduce")
        if color_scheme not in {"light", "dark", "no-preference"}:
            raise VisualCaptureError(
                "visual_capture.manifest_invalid", "color_scheme is invalid")
        if reduced_motion not in {"reduce", "no-preference"}:
            raise VisualCaptureError(
                "visual_capture.manifest_invalid", "reduced_motion is invalid")
        normalized_targets.append({
            "id": target_id,
            "title": str(target.get("title") or target_id)[:160],
            "path": _route(target.get("path"), field="target.path"),
            "viewport": {"width": width, "height": height},
            "wait_for": wait_for, "wait_after_ms": wait_after,
            "full_page": target.get("full_page") is True,
            "color_scheme": color_scheme,
            "reduced_motion": reduced_motion,
        })
    return {
        "contract_version": CONTRACT_VERSION,
        "server": {
            "command": _argv(server.get("command")),
            "cwd": _relative_directory(server.get("cwd")),
            "ready_path": _route(
                server.get("ready_path"), field="server.ready_path"),
            "timeout_seconds": timeout,
        },
        "targets": normalized_targets,
    }


# This standalone program is passed verbatim to a contained ``python3 -c``.
# It imports no Agent OS module, so foreign repositories cannot shadow trusted
# harness code through their own Python package names.
WORKER_SOURCE = r'''\
import hashlib, json, os, socket, subprocess, sys, time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from playwright.sync_api import sync_playwright, expect

scratch = Path(os.environ["TMPDIR"])
manifest = json.loads(sys.argv[2])
browser_executable = sys.argv[1]
# Chromium intentionally ignores TMPDIR on macOS.  Its documented hermetic
# override keeps ProcessSingleton sockets and other temporary files inside the
# verifier's only writable root instead of the ambient Darwin temp directory.
os.environ["MAC_CHROMIUM_TMPDIR"] = str(scratch)
server = None
server_log = None
server_log_path = scratch / "preview-server.log"

def bounded_text(value, limit=700000):
    data = str(value or "").encode("utf-8")
    return data[:limit].decode("utf-8", errors="ignore")

def write_result(value):
    # The preview server's stdout is redirected to its own log and its other
    # descriptors are closed. Only this trusted worker owns this output pipe.
    print("AGENTOS_BROWSER_CAPTURE=" + json.dumps(value, sort_keys=True), flush=True)

def server_tail():
    try:
        if server_log is not None:
            server_log.flush()
        return bounded_text(server_log_path.read_text(
            encoding="utf-8", errors="replace"), 2000)
    except Exception:
        return ""

try:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    command = [part.replace("{port}", str(port))
               for part in manifest["server"]["command"]]
    server_cwd = (Path.cwd() / manifest["server"]["cwd"]).resolve()
    if not server_cwd.is_relative_to(Path.cwd().resolve()):
        raise RuntimeError("server cwd escaped repository")
    server_log = server_log_path.open("wb")
    server = subprocess.Popen(
        command, cwd=server_cwd, env=os.environ.copy(), stdin=subprocess.DEVNULL,
        stdout=server_log, stderr=subprocess.STDOUT, close_fds=True,
    )
    base_url = "http://127.0.0.1:" + str(port)
    ready_url = base_url + manifest["server"]["ready_path"]
    deadline = time.monotonic() + float(manifest["server"]["timeout_seconds"])
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise RuntimeError(
                "preview server exited before readiness: " + server_tail())
        try:
            with urlopen(ready_url, timeout=0.5) as response:
                if response.status < 500:
                    break
        except HTTPError as error:
            if error.code < 500:
                break
        except (OSError, URLError):
            pass
        time.sleep(0.1)
    else:
        raise RuntimeError(
            "preview server did not become ready: " + server_tail())

    captures = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=browser_executable, headless=True)
        browser_version = browser.version
        try:
            for index, target in enumerate(manifest["targets"]):
                context = browser.new_context(
                    viewport=target["viewport"],
                    color_scheme=target["color_scheme"],
                    reduced_motion=target["reduced_motion"],
                )
                page = context.new_page()
                console = []
                page.on("console", lambda message: console.append({
                    "kind": "console", "type": message.type,
                    "text": bounded_text(message.text, 2000),
                }) if message.type in ("error", "warning") else None)
                page.on("pageerror", lambda error: console.append({
                    "kind": "pageerror", "type": type(error).__name__,
                    "text": bounded_text(error, 2000),
                }))
                url = base_url + target["path"]
                page.goto(url, wait_until="domcontentloaded",
                          timeout=int(float(manifest["server"]["timeout_seconds"]) * 1000))
                page.locator(target["wait_for"]).first.wait_for(
                    state="visible",
                    timeout=int(float(manifest["server"]["timeout_seconds"]) * 1000))
                if target["wait_after_ms"]:
                    page.wait_for_timeout(target["wait_after_ms"])
                criterion_checks = []
                for check in target.get("criterion_checks", []):
                    try:
                        if criterion_checks:
                            page.goto(url, wait_until="domcontentloaded", timeout=5000)
                        if check.get("click"):
                            page.locator(check["click"]).click(timeout=5000)
                        locator = page.locator(check["selector"])
                        locator.wait_for(state="visible", timeout=5000)
                        expect(locator).to_have_text(check["text"], use_inner_text=True, timeout=5000)
                        passed = locator.inner_text(timeout=5000).strip() == check["text"]
                    except Exception:
                        passed = False
                    criterion_checks.append({**check, "passed": passed})
                prefix = str(index) + "-" + target["id"]
                screenshot_path = scratch / (prefix + ".jpg")
                screenshot = b""
                for quality in (82, 68, 54, 40):
                    screenshot = page.screenshot(
                        type="jpeg", quality=quality,
                        full_page=target["full_page"])
                    if len(screenshot) <= 680000:
                        break
                screenshot_path.write_bytes(screenshot)
                dom_path = scratch / (prefix + ".html")
                dom = bounded_text(page.content())
                dom_path.write_text(dom, encoding="utf-8")
                accessibility_path = scratch / (prefix + ".a11y.yaml")
                try:
                    accessibility = page.locator("body").aria_snapshot(
                        timeout=int(float(manifest["server"]["timeout_seconds"]) * 1000))
                except Exception as error:
                    accessibility = ""
                    console.append({"kind": "accessibility_error",
                                    "type": type(error).__name__,
                                    "text": bounded_text(error, 2000)})
                accessibility = bounded_text(accessibility)
                accessibility_path.write_text(accessibility, encoding="utf-8")
                console_path = scratch / (prefix + ".console.json")
                console_text = json.dumps(console[:100], sort_keys=True)
                console_path.write_text(console_text, encoding="utf-8")
                captures.append({
                    "target_id": target["id"], "title": target["title"],
                    "route": target["path"], "viewport": target["viewport"],
                    "screenshot": screenshot_path.name,
                    "dom": dom_path.name,
                    "accessibility": accessibility_path.name,
                    "console": console_path.name,
                    "criterion_checks": criterion_checks,
                    "sha256": {key: hashlib.sha256(value).hexdigest() for key, value in {
                        "screenshot": screenshot, "dom": dom.encode(),
                        "accessibility": accessibility.encode(), "console": console_text.encode(),
                    }.items()},
                })
                context.close()
        finally:
            browser.close()
    write_result({"ok": True, "browser": "chromium",
                  "browser_version": browser_version, "captures": captures})
except Exception as error:
    detail = bounded_text(str(error)[-4000:], 4000)
    try:
        write_result({"ok": False, "error": type(error).__name__,
                      "detail": detail})
    except Exception:
        pass
    print(detail, file=sys.stderr)
    raise SystemExit(1)
finally:
    if server is not None and server.poll() is None:
        server.terminate()
        try:
            server.wait(timeout=3)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=3)
    if server_log is not None:
        server_log.close()
'''


def _chromium_executable() -> tuple[Path, Path]:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            executable = Path(playwright.chromium.executable_path).resolve()
    except Exception as exc:
        raise VisualCaptureError(
            "visual_capture.browser_unavailable", _bounded_detail(exc)) from exc
    if not executable.is_file():
        raise VisualCaptureError(
            "visual_capture.browser_unavailable", "Chromium is not installed")
    bundle = next((parent for parent in executable.parents
                   if parent.name.startswith((
                       "chromium-", "chromium_headless_shell-"))), None)
    if bundle is None:
        raise VisualCaptureError(
            "visual_capture.browser_unavailable",
            "Chromium bundle identity is not recognizable",
        )
    # Full Chrome creates a ProcessSingleton socket under TMPDIR and consults
    # the host profile. Its matching headless shell needs neither behavior.
    shell_bundle = bundle.with_name(bundle.name.replace('chromium-', 'chromium_headless_shell-', 1))
    shells = [path for name in ('chrome-headless-shell', 'headless_shell')
              for path in shell_bundle.rglob(name) if path.is_file()]
    if len(shells) != 1:
        raise VisualCaptureError('visual_capture.browser_unavailable',
                                 'Install the matching Playwright Chromium headless shell.')
    executable, bundle = shells[0].resolve(), shell_bundle.resolve()
    return executable, bundle


class BrowserCaptureAdapter:
    """Run one normalized capture manifest and return bounded evidence bytes."""

    def __init__(
        self, state_root: Path, *,
        runner_factory: Callable[..., VerificationRunner] = VerificationRunner,
        browser_resolver: Callable[[], tuple[Path, Path]] = _chromium_executable,
    ) -> None:
        self.state_root = Path(state_root)
        self.runner_factory = runner_factory
        self.browser_resolver = browser_resolver

    @staticmethod
    def _scratch_file(scratch: Path, name: object, *, limit: int) -> bytes:
        candidate = scratch / str(name or "")
        try:
            resolved = candidate.resolve(strict=True)
            metadata = resolved.lstat()
        except OSError as exc:
            raise VisualCaptureError(
                "visual_capture.output_invalid", _bounded_detail(exc)) from exc
        if (not resolved.is_relative_to(scratch.resolve())
                or not resolved.is_file() or resolved.is_symlink()
                or metadata.st_size > limit):
            raise VisualCaptureError(
                "visual_capture.output_invalid", "capture output escaped bounds")
        return resolved.read_bytes()

    def capture(
        self, *, repository_root: Path, base_commit: str, head_commit: str,
        manifest: dict,
    ) -> dict:
        executable, browser_bundle = self.browser_resolver()
        capture_digest = content_digest({
            "repository": str(Path(repository_root).resolve()),
            "head": head_commit, "manifest": manifest,
        })
        output_root = (
            self.state_root / "visual-capture-runs"
            / capture_digest.removeprefix("sha256:"))
        output_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        runner = self.runner_factory(output_root=output_root)
        observation = runner.run(
            argv=[
                sys.executable, "-I", "-B", "-c", WORKER_SOURCE, executable.as_posix(),
                json.dumps(manifest, sort_keys=True, separators=(",", ":")),
            ],
            cwd=Path(repository_root), base_commit=base_commit,
            head_commit=head_commit, manifest_digest=content_digest(manifest),
            manifest={"visual_capture": manifest},
            timeout_seconds=float(manifest["server"]["timeout_seconds"]) + 45,
            network=False, extra_read_roots=(browser_bundle,),
        )
        if not observation.ok:
            raise VisualCaptureError(
                "visual_capture.runtime_failed",
                _bounded_tail(observation.stderr_tail or observation.stdout_tail),
            )
        scratch = Path(str(observation.containment.get("scratch_root") or ""))
        output = self._scratch_file(output_root, Path(observation.stdout_path).name,
                                    limit=MAX_RESULT_BYTES).decode('utf-8')
        packets = [line.removeprefix('AGENTOS_BROWSER_CAPTURE=') for line in output.splitlines()
                   if line.startswith('AGENTOS_BROWSER_CAPTURE=')]
        if len(packets) != 1:
            raise VisualCaptureError('visual_capture.output_invalid', 'No unique harness output packet.')
        try:
            result = json.loads(packets[0])
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise VisualCaptureError(
                "visual_capture.output_invalid", _bounded_detail(exc)) from exc
        if result.get("ok") is not True or not isinstance(
                result.get("captures"), list):
            raise VisualCaptureError(
                "visual_capture.runtime_failed", _bounded_detail(result))
        expected = [target["id"] for target in manifest["targets"]]
        if [row.get("target_id") for row in result["captures"]] != expected:
            raise VisualCaptureError(
                "visual_capture.output_invalid", "capture targets do not match manifest")
        captures = []
        for target, row in zip(manifest["targets"], result["captures"]):
            screenshot = self._scratch_file(
                scratch, row.get("screenshot"), limit=MAX_PREVIEW_BYTES)
            if not screenshot.startswith(b"\xff\xd8\xff"):
                raise VisualCaptureError(
                    "visual_capture.output_invalid", "preview is not JPEG")
            dom = self._scratch_file(
                scratch, row.get("dom"), limit=MAX_TEXT_RESULT_BYTES).decode(
                    "utf-8", errors="replace")
            accessibility = self._scratch_file(
                scratch, row.get("accessibility"),
                limit=MAX_TEXT_RESULT_BYTES).decode("utf-8", errors="replace")
            console = self._scratch_file(
                scratch, row.get("console"), limit=MAX_RESULT_BYTES).decode(
                    "utf-8", errors="replace")
            for key, value in {'screenshot': screenshot, 'dom': dom.encode(),
                               'accessibility': accessibility.encode(), 'console': console.encode()}.items():
                if hashlib.sha256(value).hexdigest() != row.get('sha256', {}).get(key):
                    raise VisualCaptureError('visual_capture.output_invalid', 'Captured artifact changed.')
            captures.append({
                "target": target, "preview": screenshot, "dom": dom,
                "accessibility": accessibility, "console": console,
                "criterion_checks": row.get("criterion_checks", []),
            })
        return {
            "manifest_digest": content_digest(manifest),
            "browser": str(result.get("browser") or "chromium")[:40],
            "browser_version": str(result.get("browser_version") or "")[:120],
            "containment": {
                "provider": observation.containment.get("provider"),
                "applied": observation.containment.get("applied") is True,
                "network": observation.containment.get("network"),
                "profile_digest": observation.containment.get("profile_digest"),
            },
            "captures": captures,
        }


def _capture_source(graph, run_id: str) -> tuple[list[str], object | None]:
    candidates = [
        node for _, node in graph.neighbors(
            run_id, edge_type="reviewed_by", direction="out")
        if node.type == "Review" and is_binding_review(node.payload)
    ]
    if not candidates:
        candidates = [
            node for _, node in graph.neighbors(
                run_id, edge_type="produced", direction="out")
            if node.type == "Evidence" and node.payload.get("manifest")
        ]
    source = candidates[-1] if candidates else None
    manifest = source.payload.get("manifest") if source else {}
    entries = manifest.get("entries") if isinstance(manifest, Mapping) else []
    paths = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, Mapping):
            continue
        after = entry.get("after")
        if not isinstance(after, Mapping) or after.get("present") is not True:
            continue
        path = str(entry.get("new_path") or after.get("path") or "")
        candidate = PurePosixPath(path)
        if (path and not candidate.is_absolute() and ".." not in candidate.parts
                and path not in paths):
            paths.append(candidate.as_posix())
    return (paths if len(paths) <= 64 else []), source


def _record_capture_receipt(
    service, *, effect: str, capture_key: str, work_id: str,
    mission_id: str, run_id: str, head_commit: str,
    target_id: str | None = None, version_id: str | None = None,
    error: str | None = None, detail: object = None,
) -> object:
    with service.graph.transaction() as tx:
        from .storage.node_reads import select
        row = next(iter(select(service.graph, 'Receipt', payload={
            'effect': effect, 'capture_key': capture_key}, limit=1)), None)
        if row:
            return row
        receipt = tx.put_node("Receipt", {
            "effect": effect, "contract_version": CONTRACT_VERSION,
            "capture_key": capture_key, "work_id": work_id,
            "mission_id": mission_id, "run_id": run_id,
            "head_commit": head_commit,
            **({"target_id": target_id} if target_id else {}),
            **({"version_id": version_id} if version_id else {}),
            **({"error": error, "detail": _bounded_detail(detail)}
               if error else {}),
        }, {"creator": "agentos"})
        for node_id in (version_id, mission_id, run_id):
            if node_id and service.graph.get(node_id) is not None:
                tx.put_edge(receipt.id, node_id, "receipt_of")
    return receipt


def capture_build_visuals(
    service, *, mission_id: str, run, allocation, head_commit: str,
    mission_payload: Mapping[str, object],
    adapter: BrowserCaptureAdapter | None = None,
) -> dict:
    """Capture configured routes after review without changing Build truth."""
    binding = mission_payload.get("work_binding")
    work_id = str(binding.get("work_id") or "") \
        if isinstance(binding, Mapping) else ""
    if not work_id:
        return {"status": "not_applicable", "reason": "no_work_binding"}
    capture_key = content_digest({
        "kind": "visual_capture_attempt", "mission_id": mission_id,
        "run_id": run.id, "head_commit": head_commit,
    })
    try:
        manifest = load_capture_manifest(Path(allocation.worktree_path))
        if manifest is None:
            return {"status": "not_configured"}
        if not _COMMIT.fullmatch(str(head_commit)):
            raise VisualCaptureError(
                "visual_capture.head_invalid", "reviewed head is not a commit")
        adapter = adapter or BrowserCaptureAdapter(service.state_root)
        observed = adapter.capture(
            repository_root=Path(allocation.worktree_path),
            base_commit=str(allocation.base_commit),
            head_commit=str(head_commit), manifest=manifest,
        )
        source_paths, source_evidence = _capture_source(
            service.graph, run.id)
        source_refs = [mission_id, run.id]
        if source_evidence is not None:
            source_refs.append(source_evidence.id)
        versions = []
        for captured in observed["captures"]:
            target = captured["target"]
            target_key = content_digest({
                "attempt": capture_key,
                "manifest": observed["manifest_digest"],
                "target": target["id"],
            })
            version = VisualHistory(service).capture_automatic(
                work_id,
                capture_identity={
                    "key": target_key, "mission_id": mission_id,
                    "run_id": run.id, "target_id": target["id"],
                    "head_commit": head_commit,
                },
                title=target["title"],
                summary=(
                    "Automatically captured from the exact delivered candidate "
                    "when the Build became ready to inspect."
                ),
                source={
                    "repository_root": str(
                        (mission_payload.get("repository") or {}).get("root") or ""),
                    "commit": head_commit, "paths": source_paths,
                },
                view={"route": target["path"],
                      "viewport": target["viewport"]},
                preview={
                    "mime_type": "image/jpeg",
                    "base64": base64.b64encode(captured["preview"]).decode(),
                },
                structure={
                    "dom": captured["dom"],
                    "accessibility": captured["accessibility"],
                    "console": captured["console"],
                },
                runtime={
                    "replay_commands": [manifest["server"]["command"]],
                    "verification_commands": list(
                        mission_payload.get("verification_commands") or []),
                    "notes": (
                        f"{observed['browser']} {observed['browser_version']}; "
                        f"contained={observed['containment']['applied']}; "
                        f"network={observed['containment']['network']}; "
                        + ("exact changed paths recorded" if source_paths else
                           "changed path set unavailable or exceeded capture bound")
                    ),
                },
                attribution={
                    "basis": "exact",
                    "summary": (
                        "The Work binding, Mission, Run, delivered head, and "
                        "capture target are recorded as exact identities."
                    ),
                    "steps": [
                        {"kind": "request", "label": "Approved Build intent",
                         "detail": str(mission_payload.get("goal") or ""),
                         "source_refs": [mission_id]},
                        {"kind": "execution", "label": "Candidate run",
                         "detail": f"Produced delivered commit {head_commit}.",
                         "source_refs": [run.id]},
                        {"kind": "delivery", "label": "Delivery capture boundary",
                         "detail": "Captured only after the artifact reached a stable delivery state.",
                         "source_refs": source_refs[2:]},
                    ],
                },
            )
            _record_capture_receipt(
                service, effect="visual_capture_completed",
                capture_key=target_key, work_id=work_id,
                mission_id=mission_id, run_id=run.id,
                head_commit=head_commit, target_id=target["id"],
                version_id=version["id"],
            )
            versions.append(version["id"])
        return {"status": "captured", "version_ids": versions}
    except Exception as exc:
        code = str(getattr(exc, "code", type(exc).__name__))[:120]
        _record_capture_receipt(
            service, effect="visual_capture_failed", capture_key=capture_key,
            work_id=work_id, mission_id=mission_id, run_id=run.id,
            head_commit=str(head_commit), error=code,
            detail=getattr(exc, "detail", str(exc)),
        )
        return {"status": "degraded", "error": code}
