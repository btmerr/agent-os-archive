"""Serve the native Canvas revision proof: python -B -m tests.canvas_revision_fixture.

Only 127.0.0.1:8767 is served. No live configuration or credentials are read.
Every Work revision carries canvas_changes, computed with the server's
moved/added/removed/annotated rules, and canvas_undo_available, true only
after a canvas-only save. POST /api/v1/canvas-fixture/history seeds a
two-revision Canvas history whose undo restores revision 1's arrangement.
"""

import copy
import re
import signal
from urllib.parse import urlsplit

from agentos.work_product import _canvas_changes
from tools import verify_work_browser as fixture

EXTRA_SECTIONS = [
    {"heading": "Open questions",
     "items": ["Which backfills need research mode first?"]},
    {"heading": "Risks",
     "items": ["A silent quality downgrade during long backfills."]},
]

FIRST_CANVAS = {"view": "canvas", "items": [
    {"id": "section-2", "x": 24, "y": 24},
    {"id": "section-3", "x": 344, "y": 24},
    {"id": "section-4", "x": 24, "y": 244},
]}

SECOND_CANVAS = {"view": "canvas", "items": [
    {"id": "section-2", "x": 24, "y": 464},
    {"id": "section-3", "x": 344, "y": 24,
     "note": "Confirm with the release owner."},
    {"id": "section-5", "x": 344, "y": 244},
]}


class Runtime(fixture.FixtureRuntime):
    def __init__(self, config):
        super().__init__(config)
        self.previous_work = None
        self.work = self.canvas_work(fixture._work_detail(canvas=copy.deepcopy(FIRST_CANVAS)))

    def canvas_work(self, work, previous=None, operation="save"):
        """Decorate one Work revision with the server's Canvas fields."""
        work["content"]["sections"] += copy.deepcopy(EXTRA_SECTIONS)
        work["content"]["canvas_changes"] = _canvas_changes(
            {"canvas": work["content"]["canvas"]},
            None if previous is None else {
                "canvas": previous["content"]["canvas"],
                "number": previous["revision"]["number"],
            })
        work["canvas_undo_available"] = (
            previous is not None and operation == "save"
            and work["content"]["canvas"] != previous["content"]["canvas"]
            and work["content"]["draft_question"] == previous["content"]["draft_question"]
            and work["accepted_suggestions"] == previous["accepted_suggestions"])
        return work

    def next_revision(self, *, operation="save", draft=None, accepted=None,
                      undo_available=False, canvas=None):
        previous = self.work
        number = int(previous["revision"]["number"]) + 1
        work = fixture._work_detail(
            draft=previous["content"]["draft_question"] if draft is None else str(draft),
            revision_number=number,
            revision_digest=f"digest-work-{number}",
            accepted=previous["accepted_suggestions"] if accepted is None else accepted,
            undo_available=undo_available,
            canvas=copy.deepcopy(previous["content"]["canvas"] if canvas is None else canvas))
        self.previous_work = previous
        self.work = self.canvas_work(work, previous, operation)
        return self.work

    def seed_history(self):
        """Revision 2 moves, annotates, removes and adds one section each."""
        self.requests = []
        self.prior_suggestion_work = None
        self.previous_work = None
        self.work = self.canvas_work(fixture._work_detail(canvas=copy.deepcopy(FIRST_CANVAS)))
        return self.next_revision(canvas=copy.deepcopy(SECOND_CANVAS))

    def undo_canvas(self):
        """Restore the previous arrangement as the next revision, or None."""
        if not self.work.get("canvas_undo_available") or self.previous_work is None:
            return None
        return self.next_revision(
            operation="undo", canvas=copy.deepcopy(self.previous_work["content"]["canvas"]))


class Handler(fixture.Handler):
    def _next_revision(self, *, draft=None, accepted=None, undo_available=False, canvas=None):
        operation = self.runtime.requests[-1]["operation"] if self.runtime.requests else "revise"
        self.runtime.next_revision(
            operation="save" if operation == "revise" else operation,
            draft=draft, accepted=accepted, undo_available=undo_available, canvas=canvas)

    def _undo(self, request):
        if (not self.runtime.work.get("canvas_undo_available")
                or self.config.canvas_save_result != "success"):
            return super()._undo(request)
        if not self._require_base_digest(request, "undo"):
            return
        return self._json(self.runtime.undo_canvas())

    def do_POST(self):
        if re.fullmatch(r"/api/(?:agent/)?v1/canvas-fixture/history", urlsplit(self.path).path):
            return self._json(self.runtime.seed_history())
        return super().do_POST()


def main():
    config = fixture.FixtureConfig()
    runtime = Runtime(config)
    server = fixture.FixtureServer(("127.0.0.1", 8767), Handler, config, runtime)
    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    print("Canvas revision fixture ready on 8767", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
