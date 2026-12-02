"""Pinned, optional WebAuthn edge dependency; imports never enable login."""

from importlib import import_module
from importlib.metadata import version, PackageNotFoundError


def load():
    try:
        if version('webauthn') != '3.0.1':
            raise ImportError()
        return import_module('webauthn')
    except (ImportError,PackageNotFoundError):
        raise RuntimeError('governance.webauthn_unavailable: install the pinned agentos[auth] extra') from None
