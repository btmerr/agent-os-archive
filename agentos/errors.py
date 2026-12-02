"""The service-layer error type, shared by the service and its coordinators."""

from __future__ import annotations


class ServiceError(RuntimeError):
    def __init__(self, code: str, detail: object = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


def lost_race_as_conflict(exc: Exception) -> Exception:
    """A stale workflow version as the conflict the API reports; else ``exc``.

    Another writer moved the Build while the request ran. An approval starts
    the run itself, so a start sent right after it lost that race and
    answered 500 internal_error (2026-11-28). The caller reads the Build
    again; nothing is wrong with the server.
    """
    from .workflow import STALE_CODES, WorkflowError
    if isinstance(exc, WorkflowError) and exc.code in STALE_CODES:
        return ServiceError(exc.code, exc.detail)
    return exc
