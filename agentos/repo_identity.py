"""Canonical repository identity for admission and operational locking.

Graph artifacts deliberately keep the checkout path that was observed when
they were created.  This module supplies the separate, current operational
identity used when those artifacts contend for repository-scoped resources.
"""

from __future__ import annotations

import configparser
import json
import os
from pathlib import Path
import re
import subprocess
import threading
from urllib.parse import urlsplit


ALIAS_MAP_FILENAME = "repository-aliases.json"
# A wedged filesystem (stuck file provider, dead mount) makes plain open()
# and stat() block indefinitely. Identity resolution runs during serve
# startup and in board sweeps, so every filesystem touch of a recorded root
# is bounded: a probe that misses this deadline marks the root unreachable
# for the life of the process instead of hanging its caller (2026-08-20: a
# wedged ~/Documents kept the serve from ever binding its port).
PROBE_TIMEOUT_SECONDS = 5.0
_UNREACHABLE_ROOTS: set[str] = set()
_UNREACHABLE_GUARD = threading.Lock()


def _bounded_probe(root: str, work, *, timeout: float = PROBE_TIMEOUT_SECONDS):
    """Run ``work`` in a daemon thread with a deadline.

    Returns ``work()``'s result, re-raises its exception, or raises
    ``repository_identity.unreachable`` on deadline — recording the root so
    later probes refuse instantly and the one leaked (parked) thread per
    wedged root stays bounded.
    """
    key = str(root)
    with _UNREACHABLE_GUARD:
        if key in _UNREACHABLE_ROOTS:
            raise RepositoryIdentityError(
                "repository_identity.unreachable",
                f"{key}: filesystem probe previously timed out")
    outcome: list = []

    def _run() -> None:
        try:
            outcome.append(("ok", work()))
        except BaseException as exc:  # propagated to the caller below
            outcome.append(("err", exc))

    worker = threading.Thread(
        target=_run, daemon=True, name="repo-identity-probe")
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        with _UNREACHABLE_GUARD:
            _UNREACHABLE_ROOTS.add(key)
        raise RepositoryIdentityError(
            "repository_identity.unreachable",
            f"{key}: filesystem probe did not answer within {timeout:g}s")
    kind, value = outcome[0] if outcome else ("ok", None)
    if kind == "err":
        raise value
    return value


def bounded_resolve(value: str | Path) -> str:
    """Bounded ``Path.resolve()`` for recorded repository roots.

    Resolution stats the path, and a wedged filesystem makes that block
    forever. On timeout or a known-unreachable root the RAW string comes
    back instead: comparisons simply fail to match, which is the safe
    outcome for a root nobody can currently reach.
    """
    raw = str(value)
    try:
        return str(_bounded_probe(
            raw, lambda: Path(raw).expanduser().resolve().as_posix()))
    except RepositoryIdentityError:
        return raw
    except (OSError, RuntimeError, ValueError):
        return raw


def root_is_reachable_git(root: str | Path) -> bool:
    """Bounded ``<root>/.git`` existence check for repository sweeps."""
    try:
        return bool(_bounded_probe(
            str(root), lambda: (Path(root) / ".git").exists()))
    except RepositoryIdentityError:
        return False
    except (OSError, RuntimeError, ValueError):
        return False
_SCP_REMOTE = re.compile(
    r"^(?:[^@/:]+@)?(?P<host>[^/:]+):(?P<path>[^?#]+)$")
_IDENTITY = re.compile(r"^[^\x00-\x20\x7f]{1,512}$")
_GIT_ENV_KEYS = ("DEVELOPER_DIR",)
_GITHUB_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class RepositoryIdentityError(ValueError):
    """A stable refusal to use malformed repository identity configuration."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def _resolved_path(value: str | Path) -> str:
    try:
        return Path(value).expanduser().resolve().as_posix()
    except (OSError, RuntimeError, ValueError) as exc:
        raise RepositoryIdentityError(
            "repository_identity.path_invalid", str(value)) from exc


def normalize_origin(remote: str) -> str | None:
    """Return ``host/path`` for a network Git origin.

    Protocol, credentials, a trailing slash, and the conventional ``.git``
    suffix do not participate in identity.  Hosts are case-insensitive.
    GitHub repository paths are case-insensitive as well; paths on other
    servers retain their case.
    """
    value = str(remote or "").strip()
    if not value:
        return None
    host = ""
    path = ""
    scp = _SCP_REMOTE.fullmatch(value)
    if scp and "://" not in value:
        host, path = scp.group("host"), scp.group("path")
    else:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"git", "http", "https", "ssh"}:
            return None
        if not parsed.hostname:
            return None
        host = parsed.hostname
        try:
            if parsed.port:
                host = f"{host}:{parsed.port}"
        except ValueError:
            return None
        path = parsed.path
    host = host.lower().rstrip(".")
    path = re.sub(r"/+", "/", path).strip("/")
    if path.lower().endswith(".git"):
        path = path[:-4]
    path = path.rstrip("/")
    parts = path.split("/") if path else []
    if (not host or not parts or any(
            not part or part in {".", ".."} for part in parts)):
        return None
    if host == "github.com":
        path = path.lower()
    identity = f"{host}/{path}"
    return identity if _IDENTITY.fullmatch(identity) else None


def github_slug(remote: str) -> str | None:
    """Bare ``owner/repo`` GitHub slug for every accepted origin spelling.

    The GitHub-only product surfaces (the repository registry, planning
    observation) need this narrower form; every other identity consumer
    should prefer ``normalize_origin``'s host-qualified identity instead.
    """
    identity = normalize_origin(remote)
    if identity is None:
        return None
    host, _, path = identity.partition("/")
    if host != "github.com" or not _GITHUB_SLUG.fullmatch(path) or ".." in path:
        return None
    return path


def _alias_identity(value: object) -> str:
    if not isinstance(value, str) or not _IDENTITY.fullmatch(value):
        raise RepositoryIdentityError(
            "repository_identity.alias_map_invalid",
            "alias identities must be non-empty strings without whitespace")
    if value.startswith("/") or value.startswith("~"):
        return _resolved_path(value)
    return value


def load_alias_map(path: str | Path) -> dict[str, str]:
    """Load and validate the owner-editable checkout-to-identity map.

    The file is a JSON object mapping absolute checkout paths to a shared
    identity string.  ``{"aliases": {...}}`` is also accepted so operators
    may use an explicit envelope.  A missing file means no aliases.
    """
    source = Path(path)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RepositoryIdentityError(
            "repository_identity.alias_map_invalid",
            source.as_posix()) from exc
    if (isinstance(raw, dict) and set(raw) == {"aliases"}
            and isinstance(raw.get("aliases"), dict)):
        raw = raw["aliases"]
    if not isinstance(raw, dict):
        raise RepositoryIdentityError(
            "repository_identity.alias_map_invalid",
            "top level must be an object")
    aliases: dict[str, str] = {}
    for checkout, identity in raw.items():
        if not isinstance(checkout, str) or not checkout.strip():
            raise RepositoryIdentityError(
                "repository_identity.alias_map_invalid",
                "alias paths must be non-empty strings")
        normalized = _resolved_path(checkout)
        if not Path(checkout).expanduser().is_absolute():
            raise RepositoryIdentityError(
                "repository_identity.alias_map_invalid",
                f"alias path must be absolute: {checkout}")
        canonical = _alias_identity(identity)
        previous = aliases.get(normalized)
        if previous is not None and previous != canonical:
            raise RepositoryIdentityError(
                "repository_identity.alias_map_invalid",
                f"conflicting alias path: {normalized}")
        aliases[normalized] = canonical
    return aliases


def _git_config_for_checkout(root: str | Path) -> Path:
    checkout = Path(root).expanduser()
    git_marker = checkout / ".git"
    git_config = git_marker / "config"
    if not git_marker.is_file():
        return git_config
    try:
        marker = git_marker.read_text(encoding="utf-8").strip()
        if not marker.startswith("gitdir:"):
            return git_config
        git_dir = Path(marker.removeprefix("gitdir:").strip())
        if not git_dir.is_absolute():
            git_dir = (checkout / git_dir).resolve()
        common = git_dir / "commondir"
        if not common.is_file():
            return git_dir / "config"
        common_dir = Path(common.read_text(encoding="utf-8").strip())
        if not common_dir.is_absolute():
            common_dir = (git_dir / common_dir).resolve()
        return common_dir / "config"
    except (OSError, UnicodeError, RuntimeError, ValueError):
        return git_config


def _origin_for_checkout(root: str) -> str | None:
    # The normal case is a literal origin in the repository's common config.
    # Reading it directly keeps admission independent of process startup cost.
    config = configparser.RawConfigParser(strict=False)
    try:
        with _git_config_for_checkout(root).open(
                encoding="utf-8") as config_file:
            config.read_file(config_file)
        origin = config.get('remote "origin"', "url", fallback="").strip()
        if origin:
            return origin
    except (OSError, UnicodeError, configparser.Error):
        pass
    # Includes and unusual Git config constructs retain the CLI fallback.
    env = {
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }
    env.update({
        key: os.environ[key] for key in _GIT_ENV_KEYS
        if os.environ.get(key)
    })
    try:
        result = subprocess.run(
            ["/usr/bin/git", "-C", root, "remote", "get-url", "origin"],
            capture_output=True, text=True, check=False, env=env,
        )
    except OSError:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def repository_identity_version(
    repository_root: str | Path, alias_map_path: str | Path,
) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """Cheap cache version for the two owner-controlled identity inputs."""
    git_config = _git_config_for_checkout(repository_root)

    def version(path: Path) -> tuple[int, int] | None:
        try:
            observed = path.stat()
            return observed.st_mtime_ns, observed.st_size
        except OSError:
            return None

    return version(Path(alias_map_path)), version(git_config)


def resolve_repository_identity(
    repository_root: str | Path,
    *,
    alias_map_path: str | Path | None = None,
) -> str:
    """Resolve one operational key without changing recorded graph payloads."""
    if not str(repository_root or "").strip():
        raise RepositoryIdentityError(
            "repository_identity.path_invalid", "repository root is required")
    raw = str(repository_root)
    root = _bounded_probe(raw, lambda: _resolved_path(raw))
    # Validate the complete owner-managed map on every load, even when this
    # checkout has an origin and therefore cannot be overridden by an alias.
    aliases = load_alias_map(alias_map_path) if alias_map_path is not None else {}
    origin = _bounded_probe(root, lambda: _origin_for_checkout(root))
    normalized_origin = normalize_origin(origin or "")
    if normalized_origin:
        return normalized_origin
    return aliases.get(root, root)


# A descriptive alias for callers that prefer the noun form.
canonical_repository_identity = resolve_repository_identity
