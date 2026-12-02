"""Single-source the authenticated GitHub git transport."""

from __future__ import annotations

from collections.abc import Mapping
import os


GITHUB_CREDENTIAL_CONFIG = (
    "-c", "credential.helper=",
    "-c", "credential.https://github.com.helper=!gh auth git-credential",
)


#: What the ``gh`` credential helper reads its login from: the home
#: directory (a Mac's keychain-backed config), or on a hosted core the
#: Machine-secret token and gh's own config directory.
_GH_LOGIN_VARIABLES = ("GH_TOKEN", "GH_CONFIG_DIR")


#: Where gh keeps its state (``gh/device-id``), config and cache. Each is
#: pinned under the private home so a relative or missing value never
#: resolves against the checkout gh runs in.
_GH_XDG_DIRECTORIES = (
    ("XDG_STATE_HOME", (".local", "state")),
    ("XDG_CONFIG_HOME", (".config",)),
    ("XDG_CACHE_HOME", (".cache",)),
)


class GitHubEnvironmentError(RuntimeError):
    """The gh environment cannot be anchored outside the repository."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _private_home() -> str:
    raw = os.environ.get("HOME")
    home = "" if raw is not None and not raw.strip() else os.path.expanduser("~")
    if home and os.path.isabs(home):
        return home
    config_dir = os.environ.get("GH_CONFIG_DIR", "")
    if config_dir and os.path.isabs(config_dir):
        return os.path.dirname(os.path.normpath(config_dir))
    raise GitHubEnvironmentError("gh.home_unresolvable")


def github_credential_environment(
    environment: Mapping[str, str],
) -> dict[str, str]:
    """Expose only what the ``gh`` helper needs for auth, nothing else."""
    home = _private_home()
    login = {name: os.environ[name] for name in _GH_LOGIN_VARIABLES if os.environ.get(name)}
    directories = {
        name: os.path.join(home, *parts)
        for name, parts in _GH_XDG_DIRECTORIES
        if not os.path.isabs(environment.get(name) or "")
    }
    return {**environment, "HOME": home, **directories, **login}


__all__ = [
    "GITHUB_CREDENTIAL_CONFIG",
    "GitHubEnvironmentError",
    "github_credential_environment",
]
