#!/usr/bin/env python3
"""Browser proof for the real Work surface.

The harness serves the production Work assets behind bounded inline API
records, exercises the calibrated interaction path, and writes screenshots
outside the repository at 1440x900 and 390x844.

Usage:
    python3 tools/verify_work_browser.py [--out DIR]

Requires Playwright (`pip install playwright && playwright install chromium`).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = REPO_ROOT / "agentos" / "web"
VIEWPORTS = (("desktop", 1440, 900), ("mobile", 390, 844))
LONG_REVISION = "3607ebc0a4cb4bcedf459492dec3c97530c91beb"
FORBIDDEN_COPY = (
    "fixture data",
    "nothing here starts a Build",
    "no effect in calibration",
    "this preview will not submit anything",
)
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".webmanifest": "application/manifest+json",
    ".png": "image/png",
    ".woff2": "font/woff2",
}

WORK_SUMMARY = {
    "work_id": "idea-I-WORK-1",
    "title": "Research/backfill quality mode",
    "repository": {"root": "/repos/ANOTHER-REPOSITORY", "slug": "ANOTHER-REPOSITORY"},
    "status": "note",
    "status_label": "Note",
    "age": "edited 12 min ago",
    "updated_at": "2026-07-26T18:00:00Z",
    "source_ref": {"id": "I-WORK-1", "kind": "idea"},
    "related_builds": [],
}
WORK_STATUS_SUMMARIES = [
    {
        **WORK_SUMMARY,
        "work_id": f"idea-I-WORK-STATUS-{index}",
        "title": title,
        "status": status,
        "status_label": label,
        "age": age,
    }
    for index, (title, status, label, age) in enumerate((
        ("A quiet Work note", "note", "Note", "3m"),
        ("Planning the release boundary", "planning", "Getting ready", "5m"),
        ("Applying the approved quality change", "building", "Building", "7m"),
        (
            "Choose the repository boundary for this deliberately long Work "
            "title without losing its current status",
            "needs_you", "Needs you", "9m",
        ),
        (
            "Review the completed quality change",
            "ready_to_review", "Ready to review", "12m",
        ),
        ("Record the merged result", "finished", "Finished", "18m"),
        (
            "Recover the unsuccessful quality change",
            "couldnt_finish", "Couldn’t finish", "22m",
        ),
        ("Inspect the stopped attempt", "stopped", "Stopped", "27m"),
        # Hostile: an inherited Object.prototype name must render quiet,
        # never resolve a class through the prototype chain.
        ("A Work with an unknown status", "toString", "Inherited", "31m"),
    ), start=1)
]
CHIP_STATUSES = frozenset({
    "planning", "building", "needs_you", "ready_to_review",
    "finished", "couldnt_finish", "stopped",
})
SUGGESTION = {
    "id": "S-WORK-1",
    "text": "Keep the research exception narrow and preserve live quality.",
    "detail": "This matches the recorded constraint for backfill processing.",
    "question_prompt": "Which live-quality checks must remain unchanged?",
    "anchor": "what-must-stay-true",
    "source_ref": {
        "id": "M-PRIOR-ART-1", "type": "Mission",
        "digest": "digest-prior-art-1",
    },
}
KNOWLEDGE = [{
    "id": "K-PROOF-1",
    "statement": "Deploys need a green release gate",
    "source_statement": (
        "Mission \"Release Agent OS safely (kernel idea "
        "01KYWZ4SGE93RNY1RJ7QXW7AD5)\" recorded that deploys need a "
        "green release gate."
    ),
    "detail": "The exact merged revision must pass the canonical gate.",
    "category": "Constraint",
    "repository": {"root": "/repos/agent-os-v1", "slug": "Agent OS"},
    "tags": ["release"],
    "recorded_at": "2026-07-26T18:00:00Z",
    "provenance": {
        "creator": "agent-os", "source_id": "E-KNOWLEDGE-PROOF-1",
        "source_type": "mission", "source_build_id": "M-WORK-1",
    },
}]
OLDER_KNOWLEDGE = [{
    "id": "K-PROOF-OLDER-1",
    "statement": "Keep recovery actions reversible",
    "source_statement": "Keep recovery actions reversible.",
    "detail": "A retry must preserve the current record and explain what happens next.",
    "category": "Decision",
    "repository": {"root": "/repos/agent-os-v1", "slug": "Agent OS"},
    "tags": ["recovery"],
    "recorded_at": "2026-07-20T15:00:00Z",
    "provenance": {
        "creator": "brian", "source_id": None,
        "source_type": "manual", "source_build_id": None,
    },
}]
VISUALS = [{
    "id": "EV-VISUAL-PROOF-1",
    "title": "Calm work review direction",
    "description": (
        "A focused mobile direction that keeps the owner’s next decision "
        "ahead of technical evidence."
    ),
    "digest": "sha256:7a8fdbbc7f12088c1a9dbadadfb98fd6",
    "accepted_at": "2026-07-29T18:30:00Z",
    "source_work": {
        "id": "idea-I-WORK-1", "title": WORK_SUMMARY["title"],
    },
    "source_build": {
        "id": "M-WORK-1", "title": "Ship the Work product",
    },
    "proof": {
        "reached": ["Merged", "Verified"],
        "levels": [
            {"key": "merged", "label": "Merged", "status": "confirmed"},
            {"key": "deployed", "label": "Deployed", "status": "not_recorded"},
            {"key": "verified", "label": "Verified", "status": "confirmed"},
        ],
    },
}]
BRAIN_GOAL = {
    "id": "G-BRAIN-PROOF",
    "statement": "Make every Agent OS surface clear and dependable.",
    "status": "active",
}
BRAIN_OPERATOR_STATUS = {
    "enabled": True,
    "role": "operator",
    "has_active_mission": True,
    "queued_follow_up_count": 0,
    "queued_steer_count": 0,
    "transport": "codex",
    "model": "gpt-5.6",
    "effort": "high",
    "goal": BRAIN_GOAL,
    "dashboard": {
        "contract_version": 1,
        "now": {
            "state": "needs_you",
            "tone": "attention",
            "label": "Needs you",
            "headline": "Approval needed",
            "summary": "The specification and its verification plan are ready.",
            "updated_at": "2026-08-09T16:00:00Z",
            "requires_action": True,
            "primary_action": {
                "kind": "review_decision",
                "label": "Review approval",
                "target_id": "D-PROOF-APPROVAL",
            },
            "target": {
                "kind": "decision",
                "id": "D-PROOF-APPROVAL",
                "label": "Review Build",
            },
        },
        "next": [],
        "recent": [],
    },
}
BRAIN_STATUS = {
    "enabled": True,
    "brain_epoch": 2,
    "mode": "interactive",
    "repo_root": "/repos/ANOTHER-REPOSITORY",
    "roles": {
        "assistant": {
            "enabled": True,
            "role": "assistant",
            "transport": "codex",
            "model": "gpt-5.6",
            "effort": "high",
            "pending_turn_count": 0,
            "error": None,
            "last": {"status": "reported"},
        },
        "operator": BRAIN_OPERATOR_STATUS,
    },
}
BRAIN_OPERATOR_ENTRIES = [
        {
            "id": "01KZBRAIN000000000000000001",
            "role": "brain",
            "kind": "decision",
            "text": (
                "This usability problem should become a clear piece of Work "
                "before implementation. The complete planning narration is "
                "retained here for inspection."
            ),
            "summary": "Proposed action: Add Work",
            "reason": (
                "This usability problem should become a clear piece of Work "
                "before implementation"
            ),
            "action_label": "Add Work",
            "detail": (
                "This usability problem should become a clear piece of Work "
                "before implementation. The complete planning narration is "
                "retained here for inspection."
            ),
            "action": "submit_idea",
            "ask_first": True,
            "agent_role": "operator",
            "brain_epoch": 2,
        },
        {
            "id": "D-PROOF-APPROVAL",
            "role": "brain",
            "kind": "authorization",
            "text": "Approve the exact Build specification?",
            "summary": "Review Build",
            "reason": "The specification and its verification plan are ready.",
            "action_label": "Review Build",
            "state_label": "Waiting for you",
            "consequence": "Brain will wait until you review this decision.",
            "action": "approve",
            "answered": False,
            "agent_role": "operator",
            "brain_epoch": 2,
        },
        {
            "id": "01KZBRAIN000000000000000003",
            "role": "brain",
            "kind": "action",
            "text": "submit_idea failed because the repository was unavailable.",
            "summary": "Add Work couldn’t finish",
            "action_label": "Add Work",
            "result": "Add Work failed because the repository was unavailable.",
            "state_label": "Couldn’t finish",
            "detail": "submit_idea failed because the repository was unavailable.",
            "action": "submit_idea",
            "status": "failure",
            "agent_role": "operator",
            "brain_epoch": 2,
        },
]
BRAIN_THREAD = {
    "enabled": True,
    "brain_epoch": 2,
    "roles": {
        "assistant": {
            "entries": [
                {
                    "id": "01KZBRAIN000000000000000010",
                    "role": "owner",
                    "kind": "chat",
                    "text": "What is Agent OS working on right now?",
                    "agent_role": "assistant",
                    "brain_epoch": 2,
                },
                {
                    "id": "01KZBRAIN000000000000000011",
                    "role": "brain",
                    "kind": "chat",
                    "text": (
                        "Operator is waiting for one approval on the assigned "
                        "Build. No unrelated work has been adopted."
                    ),
                    "summary": "One assigned Build needs your approval.",
                    "agent_role": "assistant",
                    "brain_epoch": 2,
                    "in_reply_to": "01KZBRAIN000000000000000010",
                },
            ],
        },
        "operator": {
            "goal": BRAIN_GOAL,
            "queued_follow_up_count": 0,
            "queued_steer_count": 0,
            "active_branch": None,
            "entries": BRAIN_OPERATOR_ENTRIES,
        },
    },
    "previous": {
        "count": 1,
        "entries": [{
            "id": "01KZBRAIN000000000000000000",
            "role": "brain",
            "kind": "intent",
            "text": "Previous Brain goal retained as read-only history.",
            "summary": "Previous Brain goal",
            "brain_epoch": 1,
            "agent_role": "operator",
        }],
    },
}
# After a `/repo` command the live server rebuilds both roles at the new
# root: the thread shrinks to the assignment event, the goal is gone, and
# the operator dashboard reports nothing to do.
BRAIN_MOVED_REPOSITORY = "agentos-js-trial"
BRAIN_MOVED_ROOT = "/repos/agentos-js-trial"
BRAIN_MOVED_EVENT_ID = "01KZBRAIN000000000000000077"
BRAIN_STATUS_MOVED = {
    **BRAIN_STATUS,
    "repo_root": BRAIN_MOVED_ROOT,
    "roles": {
        "assistant": BRAIN_STATUS["roles"]["assistant"],
        "operator": {
            **BRAIN_OPERATOR_STATUS,
            "has_active_mission": False,
            "goal": None,
            "dashboard": {
                "contract_version": 1,
                "now": {
                    "state": "caught_up",
                    "tone": "positive",
                    "label": "Caught up",
                    "headline": "No active assignment",
                    "summary": "Set one explicit Operator assignment.",
                    "updated_at": "2026-09-28T21:48:23Z",
                    "requires_action": False,
                    "primary_action": None,
                    "target": None,
                },
                "next": [],
                "recent": [],
            },
        },
    },
}
BRAIN_THREAD_MOVED = {
    **BRAIN_THREAD,
    "roles": {
        "assistant": {"entries": [], "error": None},
        "operator": {
            "goal": None,
            "queued_follow_up_count": 0,
            "queued_steer_count": 0,
            "active_branch": None,
            "entries": [{
                "id": BRAIN_MOVED_EVENT_ID,
                "role": "brain",
                "kind": "repository_assignment",
                "text": f"Brain moved to {BRAIN_MOVED_REPOSITORY}.",
                "summary": f"Brain moved to {BRAIN_MOVED_REPOSITORY}.",
                "action": None,
                "status": None,
                "agent_role": "operator",
                "brain_epoch": 2,
            }],
            "error": None,
        },
    },
}

MISSION_PAGE = {
    "missions": [
        {
            "mission_id": "M-HISTORY-MERGED",
            "repository": {"root": "/repos/ANOTHER-REPOSITORY", "slug": "ANOTHER-REPOSITORY"},
            "engine": "codex",
            "event_count": 12,
            "state": "DRAFT_READY",
            "displayed_state": "MERGED",
            "merged": True,
            "goal": "Make Settings easier to scan without hiding important controls",
            "updated_at": "2026-07-31T22:45:00Z",
        },
        {
            "mission_id": "M-HISTORY-SUPERSEDED",
            "repository": {"root": "/repos/ANOTHER-REPOSITORY", "slug": "ANOTHER-REPOSITORY"},
            "engine": "codex",
            "event_count": 7,
            "state": "CANCELLED",
            "displayed_state": "SUPERSEDED",
            "superseded_by": "M-HISTORY-MERGED",
            "goal": "Replace the old settings hierarchy with one clearer revision",
            "updated_at": "2026-07-31T21:30:00Z",
        },
        {
            "mission_id": "M-HISTORY-FAILED",
            "repository": {"root": "/repos/ANOTHER-REPOSITORY", "slug": "ANOTHER-REPOSITORY"},
            "engine": "codex",
            "event_count": 5,
            "state": "FAILED",
            "displayed_state": "FAILED",
            "goal": "Test recovery when a deliberately long mission title cannot finish cleanly",
            "updated_at": "2026-07-31T20:15:00Z",
        },
    ],
    "pagination": {
        "limit": 20,
        "returned": 3,
        "total": 3,
        "has_more": False,
        "next_cursor": None,
        "truncated": False,
    },
    "integrity": {"chain_healthy": True},
}

MISSION_DETAIL = {
    **MISSION_PAGE["missions"][0],
    "story": [{
        "at": "2026-07-31T22:42:00Z",
        "text": "The reviewed Settings change moved into delivery.",
    }],
    "execution_host": "local",
    "events": [
        {
            "at": "2026-07-31T22:42:00Z",
            "kind": "mission.started",
            "summary": "Execution began from the approved repository revision.",
        },
        {
            "at": "2026-07-31T22:43:00Z",
            "kind": "verification.completed",
            "summary": (
                "The focused accessibility checks passed without changing "
                "the reviewed result."
            ),
        },
        {
            "at": "2026-07-31T22:45:00Z",
            "kind": "delivery.recorded",
            "summary": "The reviewed change was delivered and recorded.",
        },
    ],
}

POLICY = {
    "workflow.mode": {
        "value": "fast", "default": "guarded", "type": "enum",
        "bounds": ["fast", "guarded"], "category": "throughput",
        "modified": True, "safety_floor": False,
    },
    "verify.scope": {
        "value": "full", "default": "full", "type": "enum",
        "bounds": ["full", "relevant"], "category": "verification",
    },
    "admission.max_concurrent_per_repo": {
        "value": 3, "default": 3, "type": "int", "bounds": [1, 32],
        "category": "admission",
    },
    "review.shadow_enabled": {
        "value": True, "default": True, "type": "bool",
        "category": "review",
    },
    "github.automerge": {
        "value": True, "default": True, "type": "bool",
        "category": "delivery",
    },
    "brain.enabled": {
        "value": True, "default": False, "type": "bool",
        "category": "brain",
    },
    "brain.mode": {
        "value": "interactive", "default": "interactive", "type": "enum",
        "bounds": ["interactive", "monitor"], "category": "brain",
    },
    "brain.transport": {
        "value": "codex", "default": "codex", "type": "enum",
        "bounds": ["codex", "claude", "grok", "kimi", "opencode"],
        "category": "brain",
    },
    "brain.model": {
        "value": "gpt-5.6", "default": "", "type": "string",
        "category": "brain", "modified": True, "safety_floor": False,
    },
    "brain.conversation_model": {
        "value": "gpt-5.6", "default": "", "type": "string",
        "category": "brain", "modified": True, "safety_floor": False,
    },
    "brain.monitor_model": {
        "value": "gpt-5.6", "default": "", "type": "string",
        "category": "brain", "modified": True, "safety_floor": False,
    },
    "brain.effort": {
        "value": "high", "default": "medium", "type": "enum",
        "bounds": ["low", "medium", "high"], "category": "brain",
    },
    "brain.autonomy": {
        "value": "ask_all", "default": "ask_all", "type": "enum",
        "bounds": ["ask_all", "light_auto", "standard_auto"],
        "category": "brain",
    },
}
DECISIONS = [{
    "decision_id": "D-PROOF-APPROVAL",
    "mission_id": "M-WORK-1",
    "title": "Review Build",
    "question": "Approve this exact specification?",
    "rationale": (
        "The requested outcome, writable paths, limits, and verification "
        "commands are ready to bind to this Build."
    ),
    "why_now": "The specification and binding proof are ready.",
    "options": ["approve", "revise", "discard"],
    "default": "none",
    "consequence_if_ignored": "This Build stays paused and no code runs.",
    "created_at": "2026-07-26T18:00:00Z",
    "risk_tier": "medium",
    "mission_goal": "Ship the Work product without losing the reviewed artifact.",
    "option_effects": {
        "approve": "Authorizes this exact digest-bound Build.",
        "revise": "Returns the specification for changes before any code runs.",
        "discard": "Stops this Build without changing the repository.",
    },
    "evidence_pack": {
        "expected_outcome": (
            "Deliver the complete digest-bound Build specification without "
            "shortening any owner-approved detail."
        ),
        "blast_radius": {
            "writable_paths": [
                "agentos/build_product.py",
                "agentos/web/work.js",
            ],
            "repository": "ANOTHER-REPOSITORY",
            "engine": "codex/gpt-5.6",
            "max_files": 6,
            "max_diff_lines": 1200,
            "network": False,
        },
        "verification_commands": [
            ["python3", "-m", "unittest", "tests.test_build_product"],
            ["node", "--check", "agentos/web/work.js"],
        ],
        "risk_tier": "medium",
        "engine_mix": {
            "planning": "codex/gpt-5.6",
            "execution": "codex/gpt-5.6",
            "review": "independent order",
        },
    },
}, {
    # Non-default Build used by DecisionDeepLinkUITests warm-route cases.
    "decision_id": "D-PROOF-SECONDARY",
    "mission_id": "M-BUILD-SECONDARY",
    "title": "Review secondary Build",
    "question": "Approve the secondary Build boundary?",
    "rationale": (
        "A second open decision proves deep links resolve the owning Build "
        "instead of always opening the default proof Build."
    ),
    "why_now": "The secondary Build is waiting on an exact boundary choice.",
    "options": ["approve", "revise", "discard"],
    "default": "none",
    "consequence_if_ignored": (
        "The secondary Build stays paused and no code runs."
    ),
    "created_at": "2026-07-26T18:05:00Z",
    "risk_tier": "medium",
    "mission_goal": "Ship the secondary Build without losing the reviewed artifact.",
    "option_effects": {
        "approve": "Authorizes this exact secondary Build.",
        "revise": "Returns the secondary specification for changes.",
        "discard": "Stops the secondary Build without changing the repository.",
    },
}]
# Not returned by /decisions — used by DecisionDeepLinkUITests stale-target.
STALE_DECISION_ID = "D-STALE-NOT-OPEN"
QUOTA_RECOVERY_DECISIONS = [{
    "decision_id": "D-PROOF-QUOTA",
    "mission_id": "M-WORK-1",
    "kind": "github_quota_recovery",
    "title": "Reviewed change can be merged",
    "question": "Make one merge attempt now?",
    "rationale": (
        "GitHub's recorded capacity window ended. Agent OS has not repeated "
        "the paused action."
    ),
    "why_now": (
        "GitHub's recorded capacity window ended. Agent OS has not repeated "
        "the paused action."
    ),
    "options": ["resume", "defer"],
    "option_labels": {
        "resume": "Merge once",
        "defer": "Keep open",
    },
    "default": "none",
    "consequence_if_ignored": (
        "The Build remains paused; no GitHub action runs automatically."
    ),
    "created_at": "2026-07-26T18:00:00Z",
    "risk_tier": "medium",
    "mission_goal": "Ship the Work product without losing the reviewed artifact.",
    "option_effects": {
        "resume": "Runs one merge attempt against the exact reviewed head.",
        "defer": "Keeps this Build paused. No GitHub action runs automatically.",
    },
}]
BUILD_SUMMARY = {
    "id": "M-WORK-1",
    "build_id": "build-M-WORK-1",
    "title": "Ship the Work product",
    "goal": "Ship the Work product",
    "state": "Building",
    "state_detail": "Checking the approved change.",
    "repository": {"root": "/repos/ANOTHER-REPOSITORY", "slug": "ANOTHER-REPOSITORY"},
    "updated_at": "2026-07-26T18:00:00Z",
}
SECONDARY_BUILD_SUMMARY = {
    "id": "M-BUILD-SECONDARY",
    "build_id": "build-M-BUILD-SECONDARY",
    "title": "Ship the secondary Build",
    "goal": "Ship the secondary Build",
    "state": "Needs you",
    "state_detail": "The secondary specification needs your approval.",
    "needs_you": True,
    "repository": {"root": "/repos/ANOTHER-REPOSITORY", "slug": "ANOTHER-REPOSITORY"},
    "updated_at": "2026-07-26T18:05:00Z",
}
BUILD_DETAIL = {
    **BUILD_SUMMARY,
    "goal": (
        "Ship the Work product from exact revision "
        f"{LONG_REVISION} without losing the reviewed artifact."
    ),
    "planning_conversation_id": "C-PROOF-1",
    "source_work": {
        "id": WORK_SUMMARY["work_id"],
        "title": WORK_SUMMARY["title"],
    },
    "current_action": {
        "decision_id": "D-PROOF-APPROVAL",
        "title": "Review Build",
        "question": "Approve this exact specification?",
        "why_now": "The specification and binding proof are ready.",
        "options": ["approve", "revise", "discard"],
        "option_effects": {
            "approve": "Authorizes this exact Build.",
            "revise": "Returns the specification for revision.",
            "discard": "Stops this Build.",
        },
        "default": "none",
    },
    "approval_specification": {
        "complete": True,
        "problems": [],
        "outcome": "Deliver the complete digest-bound Build specification without shortening a single owner-approved detail.",
        "included_scope": [
            "Project the canonical Mission payload directly into Build detail.",
            "Render every approval field before every approval choice.",
        ],
        "excluded_scope": [
            "Do not change authorization, persistence, or base movement behavior.",
        ],
        "success_criteria": [
            "A deliberately long criterion remains completely reachable and wraps safely at desktop and compact widths without ellipsis or page-level horizontal overflow.",
        ],
        "writable_paths": [
            "agentos/a/very/long/path/that/must/remain/complete/without/truncation/build_product_projection.py",
            "agentos/web/work.js",
        ],
        "verification_commands": [
            ["python3", "-m", "unittest",
             "tests.test_build_product_with_a_complete long argument", ""],
            ["node", "--check", "agentos/web/work.js"],
        ],
        "network": False,
        "limits": {
            "timeout_seconds": 1800,
            "max_files": 6,
            "max_diff_lines": 1200,
        },
        "approval_digest": "sha256:browser-proof",
        "base_commit": "abc123browserproof",
    },
    "chronology": [{
        "label": "Started from approved Work",
        "detail": "The saved revision and repository were bound.",
    }],
    "proof": {
        "mission_digest": "sha256:browser-proof",
        "base_commit": "abc123browserproof",
        "verification": {"passed": True},
    },
    "specification": {},
    "proof_spine": [
        {"key": "requested_outcome", "title": "Requested outcome",
         "status": "confirmed", "summary": "Deliver the complete digest-bound Build specification without shortening a single owner-approved detail."},
        {"key": "specification", "title": "Build specification",
         "status": "not_recorded",
         "summary": "Awaiting approval for this digest-bound specification.",
         "specification": {}},
        {"key": "verification", "title": "Verification",
         "status": "confirmed",
         "summary": f"Checks passed for exact revision {LONG_REVISION}."},
        {"key": "independent_review", "title": "Independent review",
         "status": "not_recorded"},
        {"key": "delivery", "title": "Delivery", "status": "not_recorded"},
        {"key": "merge", "title": "Merge", "status": "not_recorded"},
        {"key": "deploy", "title": "Deploy", "status": "not_recorded"},
        {"key": "unresolved_risk", "title": "Unresolved risk",
         "status": "not_recorded",
         "residual_risk": ["Independent review and deployment evidence are not recorded."],
         "missing_evidence": ["independent review", "merge", "deploy"]},
    ],
    "recovery": {},
    "intent_trace": {
        "version": 1,
        "mission_id": "M-WORK-1",
        "status": "incomplete",
        "superseded_by": None,
        "source_refs": [{
            "id": "I-WORK-1",
            "type": "Idea",
            "role": "work",
            "label": "Source Work",
            "href": "/operator#node-I-WORK-1",
            "native_deep_link": "agentos://node/I-WORK-1",
        }],
        "interpretation_delta": {
            "status": "changed",
            "source_text": "Ship the Work product.",
            "accepted_goal": (
                "Ship the Work product from the exact approved revision."
            ),
            "source_revision": None,
        },
        "criteria": [{
            "id": "M-WORK-1:criterion:1",
            "number": 1,
            "criterion": (
                "A deliberately long criterion remains completely reachable "
                "and wraps safely at desktop and compact widths."
            ),
            "status": "mission_evidence_recorded",
            "coverage_scope": "mission",
            "accepted_via": {
                "mission_id": "M-WORK-1",
                "mission_digest": "sha256:browser-proof",
                "base_commit": "abc123browserproof",
            },
            "affected": {
                "planned_paths": ["agentos/web/work.js"],
                "observed_files": ["agentos/web/work.js"],
            },
            "claims": {
                "verification": {
                    "status": "confirmed", "evidence_refs": ["E-PROOF-1"]},
                "review": {"status": "not_recorded", "evidence_refs": []},
                "outcome": {"status": "not_recorded", "evidence_refs": []},
            },
            "criterion_evidence_refs": [],
            "mission_evidence_refs": [{
                "id": "E-PROOF-1",
                "type": "Evidence",
                "role": "mission_evidence",
                "label": "Mission evidence",
                "href": "/operator#node-E-PROOF-1",
                "native_deep_link": "agentos://node/E-PROOF-1",
            }],
            "missing_links": [
                "criterion-specific evidence", "review", "outcome"],
        }],
        "missing_links": ["criterion-specific outcome coverage"],
    },
    "operator": {"mission_id": "M-WORK-1"},
}
BUILD_DETAIL["specification"] = BUILD_DETAIL["approval_specification"]
BUILD_DETAIL["proof_spine"][1]["specification"] = BUILD_DETAIL["approval_specification"]

PARTIAL_FAILED_BUILD = {
    **BUILD_DETAIL,
    "id": "M-WORK-PARTIAL",
    "build_id": "M-WORK-PARTIAL",
    "title": "Repair the partial result",
    "state": "Couldn’t finish",
    "state_detail": "The Build stopped with retained work and recorded blockers.",
    "needs_you": False,
    "current_action": None,
    "approval_specification": None,
    "proof_spine": [
        *BUILD_DETAIL["proof_spine"][:2],
        {"key": "verification", "title": "Verification", "status": "failed",
         "summary": "Checks failed."},
        {"key": "independent_review", "title": "Independent review",
         "status": "failed", "summary": "Changes requested."},
        {"key": "delivery", "title": "Delivery", "status": "confirmed",
         "url": "https://example.test/pull/failed"},
        {"key": "merge", "title": "Merge", "status": "not_recorded"},
        {"key": "deploy", "title": "Deploy", "status": "not_applicable"},
        {"key": "unresolved_risk", "title": "Unresolved risk",
         "status": "failed",
         "unresolved_work": ["Repair the failing browser assertion."],
         "residual_risk": ["The independent review was not approved."],
         "missing_evidence": ["merge"]},
    ],
}
MISSING_EVIDENCE_BUILD = {
    **BUILD_DETAIL,
    "id": "M-WORK-MISSING",
    "build_id": "M-WORK-MISSING",
    "title": "Build with missing evidence",
    "state": "Ready to review",
    "state_detail": "A result exists, but required proof is not recorded yet.",
    "needs_you": False,
    "current_action": None,
    "approval_specification": None,
    "proof_spine": [
        BUILD_DETAIL["proof_spine"][0],
        BUILD_DETAIL["proof_spine"][1],
        *[
            {"key": key, "title": title, "status": "not_recorded"}
            for key, title in (
                ("verification", "Verification"),
                ("independent_review", "Independent review"),
                ("delivery", "Delivery"), ("merge", "Merge"),
                ("deploy", "Deploy"),
            )
        ],
        {"key": "unresolved_risk", "title": "Unresolved risk",
         "status": "not_recorded",
         "missing_evidence": ["verification", "independent review",
                              "merge", "deploy"]},
    ],
}
READY_RESULT_BUILD = {
    **BUILD_DETAIL,
    "id": "M-WORK-READY",
    "build_id": "M-WORK-READY",
    "title": "Review the delivered change",
    "state": "Ready to review",
    "state_detail": "A delivered change is ready to review.",
    "needs_you": False,
    "current_action": None,
    "approval_specification": None,
    "result_action": {
        "kind": "open_delivered_change",
        "label": "Open delivered change",
        "url": "https://example.test/pull/ready",
    },
    "proof": {
        **BUILD_DETAIL["proof"],
        "delivery_url": "https://example.test/pull/ready",
    },
    "proof_spine": [
        BUILD_DETAIL["proof_spine"][0],
        BUILD_DETAIL["proof_spine"][1],
        {"key": "verification", "title": "Verification",
         "status": "confirmed", "summary": "Checks passed."},
        {"key": "independent_review", "title": "Independent review",
         "status": "confirmed", "summary": "Approved."},
        {"key": "delivery", "title": "Delivery", "status": "confirmed",
         "summary": "A delivered change is recorded.",
         "url": "https://example.test/pull/ready"},
        {"key": "merge", "title": "Merge", "status": "not_recorded"},
        {"key": "deploy", "title": "Deploy", "status": "not_recorded"},
        {"key": "unresolved_risk", "title": "Unresolved risk",
         "status": "confirmed",
         "summary": "No unresolved issue is recorded for this Build.",
         "missing_evidence": []},
    ],
}
INCOMPLETE_SPECIFICATION = {
    "complete": False,
    "problems": ["network", "limits.timeout_seconds"],
    "outcome": "Repair the incomplete specification.",
}
INCOMPLETE_SPEC_BUILD = {
    **BUILD_DETAIL,
    "id": "M-WORK-INCOMPLETE",
    "build_id": "M-WORK-INCOMPLETE",
    "title": "Build with an incomplete specification",
    "approval_specification": INCOMPLETE_SPECIFICATION,
    "specification": INCOMPLETE_SPECIFICATION,
    "proof_spine": [
        BUILD_DETAIL["proof_spine"][0],
        {
            **BUILD_DETAIL["proof_spine"][1],
            "status": "not_recorded",
            "specification": INCOMPLETE_SPECIFICATION,
        },
        *BUILD_DETAIL["proof_spine"][2:],
    ],
}

BUILD_STATE_PROOF = (
    ("M-BUILD-BUILDING", "Apply the approved change", "Building",
     "Agent OS is moving this Build forward."),
    ("M-BUILD-NEEDS-YOU", "Choose the release boundary", "Needs you",
     "Your direction is needed before this Build can continue."),
    ("M-BUILD-READY", "Review the delivered change", "Ready to review",
     "A delivered change is ready to review."),
    ("M-BUILD-FINISHED", "Record the merged result", "Finished",
     "The result is recorded as merged."),
    ("M-BUILD-COULD-NOT-FINISH", "Recover the unsuccessful change",
     "Couldn’t finish", "This Build ended without a finished result."),
    ("M-BUILD-STOPPED", "Inspect the stopped attempt", "Stopped",
     "This Build was stopped."),
)


def _build_state_proof_detail(build_id: str):
    match = next((item for item in BUILD_STATE_PROOF if item[0] == build_id), None)
    if match is None:
        return None
    _, title, state, state_detail = match
    if state == "Needs you":
        base = BUILD_DETAIL
    elif state == "Ready to review":
        base = READY_RESULT_BUILD
    elif state == "Couldn’t finish":
        base = PARTIAL_FAILED_BUILD
    else:
        base = BUILD_DETAIL
    return {
        **base,
        "id": build_id,
        "build_id": build_id,
        "title": title,
        "state": state,
        "state_detail": state_detail,
        "needs_you": state == "Needs you",
        "current_action": (
            BUILD_DETAIL["current_action"] if state == "Needs you" else None
        ),
        "result_action": (
            READY_RESULT_BUILD["result_action"]
            if state == "Ready to review" else None
        ),
        "outcome_receipt": (
            {
                "asked": "Record the merged result.",
                "delivered": "The approved change was merged and recorded.",
                "delivery_url": "https://example.test/pull/finished",
            }
            if state == "Finished" else None
        ),
        "recovery": (
            {
                "reason": "Verification did not pass.",
                "hint": "Review the failed checks, revise the Work, and try again.",
            }
            if state == "Couldn’t finish" else {}
        ),
        "intent_trace": None if state in ("Finished", "Stopped")
        else base.get("intent_trace"),
    }


def _build_state_proof_summaries():
    return [
        {
            "id": build_id,
            "build_id": build_id,
            "title": title,
            "goal": title,
            "state": state,
            "state_detail": detail,
            "needs_you": state == "Needs you",
            "repository": {"root": "/repos/ANOTHER-REPOSITORY", "slug": "ANOTHER-REPOSITORY"},
            "updated_at": "2026-07-26T18:00:00Z",
        }
        for build_id, title, state, detail in BUILD_STATE_PROOF
    ]


def _work_detail(
    summary=WORK_SUMMARY, *, draft="", revision_number=1,
    revision_digest="digest-work-1", accepted=None, undo_available=False,
    canvas=None,
):
    accepted = list(accepted or [])
    return {
        **summary,
        "status_label": (
            "Canvas" if (canvas or {}).get("view") == "canvas"
            else summary.get("status_label", "Note")
        ),
        "content": {
            "format": "note",
            "draft_question": draft,
            "accepted_suggestions": accepted,
            "canvas": canvas or {"view": "note", "items": []},
            "constraints": [
                "All live-quality checks still run.",
                "Research mode remains explicit.",
            ],
            "references": [],
            "sections": [
                {
                    "heading": "What we’re working on",
                    "body": summary["title"],
                },
                {"heading": "Where", "body": summary["repository"]["slug"]},
                {
                    "heading": "What must stay true",
                    "items": [
                        "All live-quality checks still run.",
                        "Research mode remains explicit.",
                    ],
                },
                {
                    "heading": "How we’ll know",
                    "body": (
                        "Backfill runs keep the same live-quality checks and "
                        "report research mode explicitly."
                    ),
                },
            ],
        },
        "revision": {
            "id": f"I-WORK-REV-{revision_number}",
            "digest": revision_digest,
            "number": revision_number,
            "updated_at": "2026-07-26T18:00:00Z",
        },
        "handoff": {
            "eligible": summary.get("status") == "note",
            "revision": {
                "id": f"I-WORK-REV-{revision_number}",
                "digest": revision_digest,
                "number": revision_number,
                "updated_at": "2026-07-26T18:00:00Z",
            },
            "repository": summary["repository"],
        },
        "suggestions": [] if accepted else [SUGGESTION],
        "accepted_suggestions": accepted,
        "undo_available": undo_available,
    }


@dataclass(frozen=True)
class FixtureConfig:
    """Immutable scenario configuration, resolved once per fixture server."""

    policy_available: bool = True
    missions_available: bool = True
    decisions_available: bool = True
    decisions_empty: bool = False
    quota_recovery_decision: bool = False
    decision_answer_result: str = "success"
    jobs_available: bool = True
    failed_job: bool = False
    job_retry_fails: bool = False
    backlog_available: bool = True
    backlog_empty: bool = False
    retire_result: str = "success"
    repositories_available: bool = True
    repositories_empty: bool = False
    repository_root: str = "/repos/ANOTHER-REPOSITORY"
    work_empty: bool = False
    work_create_result: str = "success"
    builds_empty: bool = False
    all_build_states: bool = False
    canvas_save_result: str = "success"

    @classmethod
    def from_args(cls, args) -> "FixtureConfig":
        """Map parsed CLI flags to one config, rejecting contradictions."""
        contradictions = (
            (args.without_decisions and args.empty_decisions,
             "--without-decisions contradicts --empty-decisions: there is "
             "no decisions route to serve empty"),
            (args.without_decisions and args.quota_recovery_decision,
             "--without-decisions contradicts --quota-recovery-decision: "
             "there is no decisions route to expose the quota decision"),
            (args.without_decisions and args.decision_answer_result != "success",
             "--without-decisions contradicts --decision-answer-result: "
             "there is no decisions route to answer"),
            (args.without_jobs and args.failed_job,
             "--without-jobs contradicts --failed-job: there is no jobs "
             "route to return the failed job"),
            (args.without_jobs and args.job_retry_fails,
             "--without-jobs contradicts --job-retry-fails: there is no "
             "jobs route to retry"),
            (args.job_retry_fails and not args.failed_job,
             "--job-retry-fails requires --failed-job: there is no failed "
             "job whose retry could fail"),
            (args.empty_builds and args.all_build_states,
             "--empty-builds contradicts --all-build-states: the Builds "
             "collection cannot be both empty and populated"),
            (args.backlog != "available" and args.retire_result != "success",
             f"--backlog {args.backlog} contradicts --retire-result: there "
             "is no retirable Idea in the Backlog"),
            (args.repositories == "unavailable"
             and args.repository_root != "/repos/ANOTHER-REPOSITORY",
             "--repositories unavailable contradicts --repository-root: "
             "there is no repository list to expose the root"),
            (args.without_missions and args.all_build_states,
             "--without-missions contradicts --all-build-states: Builds "
             "are mission projections"),
            (args.without_missions and args.empty_builds,
             "--without-missions contradicts --empty-builds: Builds are "
             "mission projections"),
        )
        for contradiction, message in contradictions:
            if contradiction:
                raise ValueError(message)
        return cls(
            policy_available=not args.without_policy,
            missions_available=not args.without_missions,
            decisions_available=not args.without_decisions,
            decisions_empty=args.empty_decisions,
            quota_recovery_decision=args.quota_recovery_decision,
            decision_answer_result=args.decision_answer_result,
            jobs_available=not args.without_jobs,
            failed_job=args.failed_job,
            job_retry_fails=args.job_retry_fails,
            backlog_available=args.backlog != "unavailable",
            backlog_empty=args.backlog == "empty",
            retire_result=args.retire_result,
            repositories_available=args.repositories != "unavailable",
            repositories_empty=args.repositories == "empty",
            repository_root=args.repository_root,
            work_empty=args.empty_work,
            work_create_result=args.work_create_result,
            builds_empty=args.empty_builds,
            all_build_states=args.all_build_states,
            canvas_save_result=args.canvas_save_result,
        )


class FixtureRuntime:
    """Mutable per-server state, built fresh from one FixtureConfig."""

    def __init__(self, config: FixtureConfig):
        self.config = config
        self.policy = {key: dict(entry) for key, entry in POLICY.items()}
        self.work = _work_detail()
        self.created_work = None
        self.created_idea = None
        self.work_create_attempts = 0
        self.work_create_attempts_by_title = {}
        self.prior_suggestion_work = None
        self.requests = []
        self.handled_work = []
        self.backlog_retired = False
        self.retire_attempts = 0
        # Linking a repository un-empties the list, so the empty flag is
        # runtime state seeded from the immutable scenario config.
        self.repositories_empty = config.repositories_empty
        self.planning_job_reads = 0
        self.reply_job_reads = 0
        self.conversation_reads = 0
        self.reply_attempts = 0
        self.ambiguous_reply_enqueued = False
        self.decision_answers = 0
        self.quota_answer = None
        self.start_requests = 0
        self.approved = False
        self.running = False
        self.start_failed = False
        self.waiting = False
        self.note_detail_reads = 0
        self.note_route_started = threading.Event()
        self.note_route_release = threading.Event()
        self.note_route_completed = threading.Event()
        self.library_route_started = threading.Event()
        self.library_route_release = threading.Event()
        self.library_route_completed = threading.Event()

    def build_detail(self):
        quota_action = {
            "decision_id": "D-PROOF-QUOTA",
            "kind": "github_quota_recovery",
            "title": "Reviewed change can be merged",
            "question": "Make one merge attempt now?",
            "why_now": (
                "GitHub's recorded capacity window ended. Agent OS has not "
                "repeated the paused action."
            ),
            "options": ["resume", "defer"],
            "option_labels": {
                "resume": "Merge once",
                "defer": "Keep open",
            },
            "option_effects": QUOTA_RECOVERY_DECISIONS[0]["option_effects"],
            "default": "none",
        }
        quota_resolved = (
            self.config.quota_recovery_decision
            and self.quota_answer is not None
        )
        return {
            **BUILD_DETAIL,
            "state": "Ready to review" if quota_resolved else "Building" if self.running else (
                "Building" if self.approved else "Needs you"
            ),
            "activity_label": (
                "Ready to review" if quota_resolved else "Building" if self.running
                else "Waiting to start" if self.waiting
                else "Ready to start" if self.approved else "Needs you"
            ),
            "state_detail": (
                "GitHub work remains paused by your choice."
                if quota_resolved and self.quota_answer == "defer" else
                "The explicitly authorized GitHub action was recorded."
                if quota_resolved else
                "Execution is running."
                if self.running else "Approval is recorded. Waiting for capacity."
                if self.waiting else "Approval is recorded. Waiting to start."
                if self.approved else (
                    "GitHub work is paused until you choose what happens next."
                    if self.config.quota_recovery_decision
                    else "The exact specification needs your approval."
                )
            ),
            "needs_you": not self.approved and not quota_resolved,
            "current_action": (
                None if self.approved or quota_resolved else (
                    quota_action if self.config.quota_recovery_decision
                    else BUILD_DETAIL["current_action"]
                )
            ),
            "start_ready": (
                self.approved and not self.running
                and not self.start_failed and not self.waiting
            ),
            "start_waiting": self.waiting and not self.running,
            "recovery": ({
                "reason": "Execution could not start.",
                "hint": "Try starting the Build again.",
                "action": "retry_run",
            } if self.start_failed and not self.running else {}),
            "operator": {
                "mission_id": "M-WORK-1",
                "raw_state": (
                    "RUNNING" if self.running
                    else "RECOVERY_REQUIRED" if self.start_failed
                    else "APPROVED" if self.approved
                    else "SPEC_READY"
                ),
                "run_id": "R-PROOF-1" if self.running else None,
            },
        }

    def build_summary(self):
        detail = self.build_detail()
        return {
            key: detail[key]
            for key in (
                "id", "build_id", "title", "goal", "state", "state_detail",
                "needs_you", "repository", "updated_at",
            )
        }

    def open_decisions(self):
        """Current open Decision payloads for /decisions and proof-state."""
        if (not self.config.decisions_available or self.config.decisions_empty
                or self.approved or self.quota_answer is not None):
            return []
        if self.config.quota_recovery_decision:
            return list(QUOTA_RECOVERY_DECISIONS)
        return list(DECISIONS)

    def secondary_build_detail(self):
        secondary_action = {
            "decision_id": "D-PROOF-SECONDARY",
            "title": "Review secondary Build",
            "question": "Approve the secondary Build boundary?",
            "why_now": "The secondary Build is waiting on an exact boundary choice.",
            "options": ["approve", "revise", "discard"],
            "option_effects": {
                "approve": "Authorizes this exact secondary Build.",
                "revise": "Returns the secondary specification for changes.",
                "discard": (
                    "Stops the secondary Build without changing the "
                    "repository."
                ),
            },
            "default": "none",
        }
        return {
            **BUILD_DETAIL,
            **SECONDARY_BUILD_SUMMARY,
            "goal": (
                "Ship the secondary Build from exact revision "
                f"{LONG_REVISION} without losing the reviewed artifact."
            ),
            "current_action": None if self.approved else secondary_action,
            "needs_you": not self.approved,
            "state": "Building" if self.approved else "Needs you",
            "state_detail": (
                "Approval is recorded. Waiting to start."
                if self.approved
                else "The secondary specification needs your approval."
            ),
            "operator": {"mission_id": "M-BUILD-SECONDARY"},
        }


class FixtureServer(ThreadingHTTPServer):
    """Fixture server owning one scenario's immutable config and its state."""

    def __init__(self, address, handler, config: FixtureConfig,
                 runtime: FixtureRuntime):
        super().__init__(address, handler)
        self.config = config
        self.runtime = runtime


class Handler(BaseHTTPRequestHandler):
    @property
    def config(self) -> FixtureConfig:
        return self.server.config

    @property
    def runtime(self) -> FixtureRuntime:
        return self.server.runtime

    def log_message(self, *_args):
        pass

    def _send(self, body: bytes, content_type: str, status: int = 200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", "agentos_csrf=proof; Path=/")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, value, status: int = 200):
        self._send(json.dumps(value).encode(), "application/json", status)

    def _harness_state(self) -> str:
        referer = self.headers.get("Referer", "")
        query = parse_qs(urlsplit(referer).query)
        return str((query.get("harness-state") or ["ready"])[0])

    def _state_response(self, kind: str):
        state = self._harness_state()
        if state == "loading":
            time.sleep(0.8)
        if state == "error":
            self._json({"error": f"{kind}.proof_error"}, 503)
            return True
        return False

    @staticmethod
    def _long_work():
        summary = {
            **WORK_SUMMARY,
            "title": (
                "Research/backfill quality mode with an intentionally long "
                "title that proves Work rows wrap without hiding their source"
            ),
        }
        return _work_detail(summary)

    @staticmethod
    def _long_build():
        return {
            **BUILD_SUMMARY,
            "title": (
                "Ship the Work product with a deliberately long Build title "
                "that proves state and repository context remain readable"
            ),
        }

    @staticmethod
    def _long_knowledge():
        return [{
            **KNOWLEDGE[0],
            "statement": (
                "The exact merged revision must pass the canonical release "
                "gate before any deployment can proceed"
            ),
            "source_statement": (
                "Mission \"Release Agent OS safely\" recorded that the exact "
                "merged revision must pass the canonical release gate before "
                "any deployment can proceed."
            ),
            "detail": (
                "This intentionally long durable record checks wrapping and "
                "provenance disclosure at compact and desktop widths."
            ),
        }]

    def do_GET(self):
        parsed = urlsplit(self.path)
        route = parsed.path
        query = parse_qs(parsed.query)
        if route == "/api/agent/v1/doctor":
            return self._json({"version": "work-proof"})
        if route == "/api/agent/v1/missions" and self.config.missions_available:
            return self._json(MISSION_PAGE)
        if route == "/api/agent/v1/missions/M-HISTORY-MERGED":
            return self._json(MISSION_DETAIL)
        if route == "/api/agent/v1/events":
            return self._json({"events": []})
        if route == "/api/agent/v1/decisions" and self.config.decisions_available:
            return self._json(self.runtime.open_decisions())
        if route == "/api/agent/v1/jobs" and self.config.jobs_available:
            if self.config.failed_job:
                return self._json([{
                    "job_id": "J-PROOF-FAILED",
                    "kind": "planning",
                    "status": "error",
                    "elapsed_seconds": 8,
                    "retry_available": True,
                    "dismiss_available": False,
                    "error": {
                        "code": "planning.unavailable",
                        "detail": "Planning stopped before a proposal was created.",
                    },
                }])
            return self._json([])
        if route == "/api/agent/v1/backlog" and self.config.backlog_available:
            ideas = []
            if not self.config.backlog_empty and not self.runtime.backlog_retired:
                ideas.append({
                    "id": "I-BACKLOG-PROOF-1",
                    "type": "Idea",
                    "created_at": "2026-07-26T18:00:00Z",
                    "payload": {
                        "text": (
                            "Make empty states lead to the next useful action. "
                            "Replace dead-end explanations with the primary action "
                            "that resolves the state while keeping search no-results "
                            "distinct. Preserve the owner’s draft and show recovery "
                            "when the prerequisite data cannot be loaded."
                        ),
                        "repository_root": "/repos/ANOTHER-REPOSITORY",
                        "tags": ["ux", "ios"],
                    },
                })
            if self.runtime.created_idea is not None:
                ideas.insert(0, self.runtime.created_idea)
            return self._json(ideas)
        if route in ("/api/v1/brain/status", "/api/agent/v1/brain/status"):
            return self._json(
                BRAIN_STATUS_MOVED if getattr(self.runtime, "brain_moved", False)
                else BRAIN_STATUS)
        if route in ("/api/v1/brain/thread", "/api/agent/v1/brain/thread"):
            return self._json(
                BRAIN_THREAD_MOVED if getattr(self.runtime, "brain_moved", False)
                else BRAIN_THREAD)
        if route == "/api/v1/cockpit/snapshot":
            return self._json({
                "cursor": "brain-proof-1",
                "resources": {
                    "director": {
                        "value": {
                            "status": BRAIN_STATUS,
                            "thread": BRAIN_THREAD,
                        },
                        "observed_at": "2026-08-11T20:00:00Z",
                        "available": True,
                        "stale": False,
                        "error": None,
                        "bounds": {"cap": 25, "truncated": False},
                    },
                },
            })
        if route == "/api/v1/cockpit/changes":
            return self._json({
                "cursor": "brain-proof-1", "invalidated": [],
            })
        if route == "/api/agent/v1/repos" and self.config.repositories_available:
            if self.runtime.repositories_empty:
                return self._json([])
            root = self.config.repository_root
            return self._json([{
                "root": root,
                "slug": root.rstrip("/").rsplit("/", 1)[-1],
                "status": "available",
            }])
        if route == "/api/agent/v1/repos/github":
            return self._json([{
                "slug": "btmerr/ANOTHER-REPOSITORY",
                "private": True,
            }])
        if route == "/api/agent/v1/policy" and self.config.policy_available:
            return self._json(self.runtime.policy)
        if route == "/api/v1/proof-state":
            open_decisions = self.runtime.open_decisions()
            return self._json({
                "planning_job_reads": self.runtime.planning_job_reads,
                "reply_job_reads": self.runtime.reply_job_reads,
                "conversation_reads": self.runtime.conversation_reads,
                "reply_attempts": self.runtime.reply_attempts,
                "ambiguous_reply_enqueued": self.runtime.ambiguous_reply_enqueued,
                "decision_answers": self.runtime.decision_answers,
                "start_requests": self.runtime.start_requests,
                "approved": self.runtime.approved,
                "running": self.runtime.running,
                "start_failed": self.runtime.start_failed,
                "waiting": self.runtime.waiting,
                "work_create_attempts": self.runtime.work_create_attempts,
                "work_create_attempts_by_title": dict(
                    self.runtime.work_create_attempts_by_title),
                "created_work": self.runtime.created_work,
                "created_idea": self.runtime.created_idea,
                "policy": self.runtime.policy,
                "requests": list(self.runtime.requests),
                # DecisionDeepLinkUITests: open decision ids + stale id that
                # is intentionally absent from the open set.
                "open_decision_ids": [
                    item["decision_id"] for item in open_decisions
                ],
                "open_decision_mission_ids": {
                    item["decision_id"]: item.get("mission_id")
                    for item in open_decisions
                },
                "stale_decision_id": STALE_DECISION_ID,
            })
        if route == "/api/v1/jobs":
            if self.runtime.ambiguous_reply_enqueued:
                return self._json([{
                    "job_id": "J-PROOF-REPLY",
                    "kind": "reply",
                    "status": "queued",
                    "accepted_at": time.time(),
                    "association": {
                        "type": "conversation",
                        "id": "C-PROOF-1",
                    },
                    "meta": {
                        "submitted_text": self.runtime.requests[-1]["message"],
                    },
                }])
            return self._json([])
        if route == "/api/v1/work":
            if self._state_response("work"):
                return
            state = self._harness_state()
            if state == "work-more-error" and query.get("cursor") == ["work-older"]:
                return self._json({"error": "work.proof_error"}, 503)
            older_page = query.get("cursor") == ["work-older"]
            records = (
                [] if state == "empty" or self.config.work_empty
                else WORK_STATUS_SUMMARIES if state == "work-statuses"
                else [{
                    **self.runtime.work,
                    "work_id": "idea-I-WORK-OLDER",
                    "title": "Keep recovery actions reversible",
                    "status": "note",
                    "status_label": "Note",
                    "updated_at": "2026-07-20T15:00:00Z",
                }] if older_page
                else [self._long_work() if state == "long" else self.runtime.work]
            )
            if (self.runtime.created_work is not None and state == "ready"
                    and not older_page):
                records = [self.runtime.created_work, *records]
            return self._json({
                "work": records,
                "pagination": {
                    "limit": 50, "returned": len(records),
                    "total": len(records) if state != "ready" else 2,
                    "truncated": state == "ready" and not older_page,
                    "next_cursor": (
                        "work-older" if state == "ready" and not older_page else None),
                },
            })
        if route == "/api/v1/work/idea-I-CREATED":
            return self._json(self.runtime.created_work or {},
                              200 if self.runtime.created_work else 404)
        if route == "/api/v1/repos":
            return self._json([{
                "root": "/repos/ANOTHER-REPOSITORY",
                "slug": "ANOTHER-REPOSITORY",
                "status": "available",
            }])
        if route == "/api/v1/builds":
            if self._state_response("builds"):
                return
            state = self._harness_state()
            if (state == "builds-more-error"
                    and query.get("cursor") == ["builds-older"]):
                return self._json({"error": "builds.proof_error"}, 503)
            older_page = query.get("cursor") == ["builds-older"]
            records = (
                [] if state == "empty" or self.config.builds_empty
                else _build_state_proof_summaries()
                if self.config.all_build_states and not older_page
                else [{
                    **self.runtime.build_summary(),
                    "id": "M-BUILD-OLDER",
                    "title": "Verify the earlier recovery flow",
                    "state": "Finished",
                    "state_detail": "This Build finished successfully.",
                    "needs_you": False,
                    "updated_at": "2026-07-20T16:00:00Z",
                }] if older_page
                else [self._long_build()
                      if state == "long" else self.runtime.build_summary()]
            )
            return self._json({
                "builds": records,
                "pagination": {
                    "limit": 50, "returned": len(records),
                    "total": (
                        len(records) if state != "ready"
                        or self.config.all_build_states else 2
                    ),
                    "truncated": (
                        state == "ready" and not older_page
                        and not self.config.all_build_states
                    ),
                    "next_cursor": (
                        "builds-older"
                        if state == "ready" and not older_page
                        and not self.config.all_build_states else None
                    ),
                },
            })
        if route == "/api/v1/builds/M-WORK-1":
            return self._json(self.runtime.build_detail())
        if route == "/api/v1/builds/M-BUILD-SECONDARY":
            return self._json(self.runtime.secondary_build_detail())
        if route == "/api/v1/builds/M-WORK-PARTIAL":
            return self._json(PARTIAL_FAILED_BUILD)
        if route == "/api/v1/builds/M-WORK-MISSING":
            return self._json(MISSING_EVIDENCE_BUILD)
        if route == "/api/v1/builds/M-WORK-READY":
            return self._json(READY_RESULT_BUILD)
        if route == "/api/v1/builds/M-WORK-INCOMPLETE":
            return self._json(INCOMPLETE_SPEC_BUILD)
        if route.startswith("/api/v1/builds/") and self.config.all_build_states:
            detail = _build_state_proof_detail(route.rsplit("/", 1)[-1])
            return self._json(detail or {"error": "build.not_found"},
                              200 if detail else 404)
        if route == "/api/v1/jobs/J-PROOF-HANDOFF":
            self.runtime.planning_job_reads += 1
            if self.runtime.planning_job_reads == 1:
                return self._json({
                    "job_id": "J-PROOF-HANDOFF",
                    "status": "queued",
                    "result": None,
                })
            if self.runtime.planning_job_reads == 2:
                return self._json({
                    "job_id": "J-PROOF-HANDOFF",
                    "status": "running",
                    "result": None,
                })
            return self._json({
                "job_id": "J-PROOF-HANDOFF",
                "status": "done",
                "result": {
                    "state": "PLANNING",
                    "conversation_id": "C-PROOF-1",
                    "message": (
                        "1. Which live-quality checks must remain unchanged?\n"
                        "2. Should research mode remain explicit?"
                    ),
                },
            })
        if route == "/api/v1/jobs/J-STUCK":
            self.runtime.planning_job_reads += 1
            state = self._harness_state()
            if state == "long-planning" and self.runtime.planning_job_reads >= 2:
                return self._json({
                    "job_id": "J-STUCK",
                    "status": "done",
                    "elapsed_seconds": 3605,
                    "result": {"mission_id": "M-WORK-1"},
                })
            return self._json({
                "job_id": "J-STUCK",
                "status": "running",
                "elapsed_seconds": (
                    3901 if state == "over-ceiling"
                    else 3600 if state == "long-planning"
                    else 1
                ),
                "result": None,
            })
        if route == "/api/v1/jobs/J-PERMANENT":
            return self._json({
                "job_id": "J-PERMANENT",
                "status": "error",
                "error": {
                    "code": "idea.retired",
                    "detail": "This Work was retired.",
                },
                "retry_available": False,
                "result": None,
            })
        if route == "/api/v1/jobs/J-PROOF-REPLY":
            self.runtime.reply_job_reads += 1
            if self.runtime.reply_job_reads == 1:
                return self._json({
                    "job_id": "J-PROOF-REPLY",
                    "status": "running",
                    "result": None,
                })
            return self._json({
                "job_id": "J-PROOF-REPLY",
                "status": "done",
                "result": {
                    "state": "SPEC_READY",
                    "conversation_id": "C-PROOF-1",
                    "mission_id": "M-WORK-1",
                    "decision_id": "D-PROOF-APPROVAL",
                },
            })
        if route == "/api/v1/conversations/C-PROOF-1":
            self.runtime.conversation_reads += 1
            answered = self._harness_state() == "answered-stale"
            return self._json({
                "conversation_id": "C-PROOF-1",
                "payload": {
                    "planning_interview": {
                        "question_batch": (
                            "1. Which live-quality checks must remain unchanged?\n"
                            "2. Should research mode remain explicit?"
                        ),
                        "owner_answer": (
                            "Keep live checks unchanged." if answered else None
                        ),
                    },
                    "work_binding": {
                        "work_id": "idea-I-WORK-1",
                        "revision_digest": "revision-proof-1",
                    },
                },
            })
        if route == "/api/v1/library/knowledge":
            if self._state_response("library"):
                return
            state = self._harness_state()
            if (state == "library-more-error"
                    and query.get("limit") == ["100"]):
                return self._json({"error": "library.proof_error"}, 503)
            gated = state in {
                "library-race-success", "library-race-error",
            }
            if gated:
                self.runtime.library_route_started.set()
                self.runtime.library_route_release.wait(timeout=5)
            if state == "library-race-error":
                self._json({"error": "library.proof_error"}, 503)
                self.runtime.library_route_completed.set()
                return
            records = (
                [] if state == "empty"
                else self._long_knowledge() if state == "long" else KNOWLEDGE
            )
            expanded = query.get("limit") == ["100"] and state != "empty"
            if expanded:
                records = records + OLDER_KNOWLEDGE
            self._json({
                "knowledge": records,
                "visuals": [] if state == "empty" else VISUALS,
                "pagination": {
                    "limit": 100 if expanded else 50,
                    "returned": len(records), "truncated": not expanded,
                },
            })
            if gated:
                self.runtime.library_route_completed.set()
            return
        if route == "/api/v1/work/idea-I-WORK-1":
            self.runtime.note_detail_reads += 1
            state = self._harness_state()
            gated = (
                state in {"note-race-success", "note-race-error"}
                or (
                    state == "note-cached-race-error"
                    and self.runtime.note_detail_reads == 2
                )
            )
            if gated:
                self.runtime.note_route_started.set()
                self.runtime.note_route_release.wait(timeout=5)
            if state in {"note-race-error", "note-cached-race-error"} and gated:
                status = 404 if state == "note-race-error" else 503
                self._json({"error": "work.proof_error"}, status)
                self.runtime.note_route_completed.set()
                return
            self._json(self.runtime.work)
            if gated:
                self.runtime.note_route_completed.set()
            return
        return self._asset(route)

    def do_POST(self):
        route = urlsplit(self.path).path
        agent_work = route == "/api/agent/v1/work"
        cookie = self.headers.get("Cookie", "")
        agent_request = route.startswith("/api/agent/v1/")
        bearer_work_handle = (
            route == "/api/v1/work/idea-I-WORK-1/handle"
            and self.headers.get("Authorization") == "Bearer proof-token"
        )
        if (not agent_request and not bearer_work_handle and (
                "agentos_csrf=proof" not in cookie
                or self.headers.get("X-Agentos-Csrf") != "proof")):
            return self._json({"error": "csrf_required"}, 403)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            request = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "invalid_request"}, 400)
        policy_match = re.fullmatch(r"/api/agent/v1/policy/(.+)", route)
        retire_match = re.fullmatch(
            r"/api/agent/v1/backlog/(I-BACKLOG-PROOF-1)/retire", route)
        if retire_match:
            reason = str(request.get("reason") or "").strip()
            self.runtime.retire_attempts += 1
            self.runtime.requests.append({
                "operation": "retire_idea",
                "idea_id": retire_match.group(1),
                "reason": reason,
                "attempt": self.runtime.retire_attempts,
            })
            if not reason:
                return self._json({
                    "error": "idea.retirement_reason_required",
                    "detail": "Enter a reason for removing this Idea.",
                }, 400)
            if self.config.retire_result == "failure" or (
                    self.config.retire_result == "failure-once"
                    and self.runtime.retire_attempts == 1):
                return self._json({
                    "error": "idea.retirement_unavailable",
                    "detail": "The Idea couldn’t be removed. Try again.",
                }, 503)
            self.runtime.backlog_retired = True
            return self._json({
                "idea_id": retire_match.group(1),
                "status": "retired",
            })
        if route == "/api/agent/v1/repos/link":
            self.runtime.repositories_empty = False
            self.runtime.requests.append({
                "operation": "link_repository",
                "slug": request.get("slug"),
            })
            return self._json({"id": "repo-job-proof", "status": "linked"})
        if route == "/api/agent/v1/jobs/J-PROOF-FAILED/retry":
            self.runtime.requests.append({"operation": "retry_job"})
            if self.config.job_retry_fails:
                return self._json({
                    "error": "planning.retry_failed",
                    "detail": "Planning is still unavailable. Try again later.",
                }, 503)
            return self._json({"status": "queued"})
        if policy_match and self.config.policy_available:
            key = policy_match.group(1)
            if key not in self.runtime.policy:
                return self._json({"error": "policy.unknown_key"}, 404)
            entry = dict(self.runtime.policy[key])
            entry["value"] = request.get("value")
            entry["modified"] = entry["value"] != entry.get("default")
            self.runtime.policy[key] = entry
            self.runtime.requests.append({
                "operation": "update_policy",
                "key": key,
                "value": request.get("value"),
                "modified": entry["modified"],
            })
            return self._json(entry)
        if route == "/api/agent/v1/backlog":
            text = str(request.get("text") or "").strip()
            repository_root = str(request.get("repo_root") or "").strip()
            if not text or not repository_root:
                return self._json({
                    "error": "idea.invalid",
                    "detail": "Idea and repository are required.",
                }, 400)
            self.runtime.created_idea = {
                "id": "I-BACKLOG-CREATED",
                "type": "Idea",
                "created_at": "2026-08-01T20:00:00Z",
                "payload": {
                    "text": text,
                    "repository_root": repository_root,
                    "tags": list(request.get("tags") or []),
                },
            }
            self.runtime.requests.append({
                "operation": "queue_idea",
                "text": text,
                "repository_root": repository_root,
                "tags": list(request.get("tags") or []),
            })
            return self._json({"idea_id": "I-BACKLOG-CREATED"}, 201)
        if route in ("/api/v1/brain/message", "/api/agent/v1/brain/message"):
            mode = str(request.get("mode") or "message")
            self.runtime.requests.append({
                "operation": "brain_message",
                "message": request.get("message"),
                "mode": mode,
                "parent_turn_id": request.get("parent_turn_id"),
                "agent_role": request.get("agent_role"),
            })
            if str(request.get("message") or "").startswith("/repo "):
                # The live server answers a /repo command with a repository
                # assignment: no turn id, an event id, and both roles rebuilt
                # at the new root, where no assignment exists yet.
                self.runtime.brain_moved = True
                return self._json({
                    "status": "accepted",
                    "agent_role": request.get("agent_role"),
                    "classification": "repository_assignment",
                    "target": request["message"][len("/repo "):],
                    "repository": BRAIN_MOVED_REPOSITORY,
                    "repo_root": BRAIN_MOVED_ROOT,
                    "previous_repo_root": "/repos/ANOTHER-REPOSITORY",
                    "changed": True,
                    "event_id": BRAIN_MOVED_EVENT_ID,
                }, 202)
            turn_id = "01KZBRAIN000000000000000099"
            return self._json({
                "status": "accepted",
                "agent_role": request.get("agent_role"),
                "classification": mode if mode in {"follow_up", "steer"} else "conversation",
                "queue_state": "queued" if mode in {"follow_up", "steer"} else None,
                "turn_id": turn_id,
                **({"branch_id": turn_id,
                    "branch_origin_id": request.get("parent_turn_id")}
                   if mode == "steer" else {}),
            }, 202)
        revision_match = re.fullmatch(
            r"/api/(?:v1|agent/v1)/work/(idea-I-WORK-1)/revisions", route)
        suggestion_match = re.fullmatch(
            r"/api/(?:v1|agent/v1)/work/(idea-I-WORK-1)"
            r"/suggestions/([^/]+)/accept",
            route,
        )
        undo_match = re.fullmatch(
            r"/api/(?:v1|agent/v1)/work/(idea-I-WORK-1)/undo", route)
        if revision_match:
            return self._revise(request)
        if suggestion_match:
            result = self._accept_suggestion(suggestion_match.group(2), request)
            if self.runtime.requests:
                self.runtime.requests[-1]["agent"] = agent_request
                self.runtime.requests[-1]["authorization"] = self.headers.get(
                    "Authorization")
            return result
        if undo_match:
            result = self._undo(request)
            if self.runtime.requests:
                self.runtime.requests[-1]["agent"] = agent_request
                self.runtime.requests[-1]["authorization"] = self.headers.get(
                    "Authorization")
            return result
        if route == "/api/v1/work/idea-I-WORK-1/handle":
            provided = str(request.get("revision_digest") or "")
            expected = self.runtime.work["revision"]["digest"]
            self.runtime.requests.append({
                "operation": "handle",
                "provided_digest": provided,
                "expected_digest": expected,
            })
            if provided != expected:
                return self._json({
                    "error": "work.revision_conflict",
                    "detail": {"revision_digest": expected},
                }, 409)
            self.runtime.handled_work.append({
                "work_id": "idea-I-WORK-1",
                "revision_digest": provided,
            })
            self.runtime.work["status"] = "planning"
            self.runtime.work["status_label"] = "Getting ready"
            self.runtime.work["handoff"]["eligible"] = False
            if self._harness_state() == "conversation":
                return self._json({
                    "conversation_id": "C-PROOF-1",
                    "work_id": "idea-I-WORK-1",
                })
            return self._json({
                "job_id": "J-PROOF-HANDOFF",
                "work_id": "idea-I-WORK-1",
            }, 202)
        if route == "/api/v1/conversations/C-PROOF-1/reply":
            answer = str(request.get("message") or "")
            self.runtime.reply_attempts += 1
            self.runtime.requests.append({
                "operation": "planning_reply",
                "conversation_id": "C-PROOF-1",
                "message": answer,
            })
            if not answer.strip():
                return self._json(
                    {"error": "planning.reply_required"}, 400)
            if self.runtime.reply_attempts == 1:
                if self._harness_state() == "ambiguous-reply":
                    self.runtime.ambiguous_reply_enqueued = True
                return self._json({
                    "error": "planning.reply_unavailable",
                    "detail": "The answer could not be sent yet.",
                }, 503)
            return self._json({"job_id": "J-PROOF-REPLY"}, 202)
        decision_answer = re.fullmatch(
            r"/api(?:/agent)?/v1/decisions/"
            r"(D-PROOF-(?:APPROVAL|QUOTA))/answer",
            route,
        )
        if decision_answer:
            self.runtime.decision_answers += 1
            self.runtime.requests.append({
                "operation": "answer_decision",
                "choice": request.get("choice"),
                "agent": route.startswith("/api/agent/"),
                "attempt": self.runtime.decision_answers,
                "idempotency_key": self.headers.get("Idempotency-Key"),
            })
            outcome = self.config.decision_answer_result
            if outcome == "failure" or (
                    outcome == "failure-once"
                    and self.runtime.decision_answers == 1):
                return self._json({
                    "error": "decision.answer_unavailable",
                    "detail": "The decision couldn’t be recorded. Try again.",
                }, 503)
            if self.runtime.approved or self.runtime.quota_answer is not None:
                return self._json(
                    {"error": "decision.already_answered"}, 409)
            allowed_choice = (
                request.get("choice") in {"resume", "defer"}
                if decision_answer.group(1) == "D-PROOF-QUOTA"
                else request.get("choice") == "approve"
            )
            if not allowed_choice:
                return self._json(
                    {"error": "decision.choice_invalid"}, 400)
            if decision_answer.group(1) == "D-PROOF-QUOTA":
                self.runtime.quota_answer = request.get("choice")
                return self._json({
                    "mission_id": "M-WORK-1",
                    "state": "DRAFT_READY",
                })
            self.runtime.approved = True
            return self._json({
                "mission_id": "M-WORK-1",
                "state": "APPROVED",
            })
        if route == "/api/v1/missions/M-WORK-1/run":
            self.runtime.start_requests += 1
            self.runtime.requests.append({
                "operation": "start_build",
                "attempt": self.runtime.start_requests,
            })
            if not self.runtime.approved:
                return self._json({"error": "run.state_invalid"}, 409)
            if self._harness_state() == "queued-start":
                self.runtime.waiting = True
                return self._json({
                    "mission_id": "M-WORK-1",
                    "state": "APPROVED",
                    "admission": {
                        "status": "queued",
                        "reason": "queued: engine at capacity",
                    },
                })
            if self._harness_state() == "recovery-200":
                self.runtime.start_failed = True
                return self._json({
                    "mission_id": "M-WORK-1",
                    "state": "RECOVERY_REQUIRED",
                })
            if self.runtime.start_requests == 1:
                self.runtime.start_failed = True
                return self._json({
                    "error": "run.dispatch_failed",
                    "detail": "Execution could not start.",
                }, 503)
            self.runtime.running = True
            self.runtime.start_failed = False
            return self._json({
                "mission_id": "M-WORK-1",
                "state": "RUNNING",
                "run_id": "R-PROOF-1",
            })
        if route == "/api/v1/missions/M-WORK-1/retry-run":
            self.runtime.start_requests += 1
            self.runtime.requests.append({
                "operation": "retry_start_build",
                "attempt": self.runtime.start_requests,
            })
            if not self.runtime.approved or not self.runtime.start_failed:
                return self._json({"error": "retry_run.not_eligible"}, 409)
            self.runtime.running = True
            self.runtime.start_failed = False
            return self._json({
                "mission_id": "M-WORK-1",
                "state": "RUNNING",
                "run_id": "R-PROOF-1",
            })
        if route not in ("/api/v1/work", "/api/agent/v1/work"):
            return self._json({"error": "not_found"}, 404)
        title = str(request.get("text") or "").strip()
        if not title:
            return self._json({"error": "idea.text_required"}, 400)
        if request.get("repo_root") != "/repos/ANOTHER-REPOSITORY":
            return self._json({"error": "idea.repo_root_required"}, 400)
        self.runtime.work_create_attempts += 1
        attempts_by_title = self.runtime.work_create_attempts_by_title
        attempt = int(attempts_by_title.get(title, 0)) + 1
        attempts_by_title[title] = attempt
        self.runtime.requests.append({
            "operation": "create_work",
            "text": title,
            "repo_root": request.get("repo_root"),
            "agent": agent_work,
            "attempt": attempt,
            "idempotency_key": self.headers.get("Idempotency-Key"),
        })
        outcome = self.config.work_create_result
        if outcome == "scripted":
            if title == "Auth failure keeps this Work draft":
                outcome = "unauthorized"
            elif title == "Offline failure keeps this Work draft":
                outcome = "offline"
            else:
                outcome = "failure-once"
        if outcome == "unauthorized":
            return self._json({
                "error": "agent.unauthorized",
                "detail": (
                    "The agent token wasn’t accepted. Check Settings, "
                    "then try again."
                ),
            }, 401)
        if outcome == "offline":
            self.close_connection = True
            return
        if outcome == "failure" or (
                outcome == "failure-once" and attempt == 1):
            return self._json({
                "error": "work.create_unavailable",
                "detail": "The Work couldn’t be added. Try again.",
            }, 503)
        summary = {
            **WORK_SUMMARY,
            "work_id": "idea-I-CREATED",
            "title": title,
            "source_ref": {"id": "I-CREATED", "kind": "idea"},
        }
        created = _work_detail(summary, revision_digest="digest-created-1")
        self.runtime.requests[-1]["work_id"] = created["work_id"]
        self.runtime.created_work = created
        return self._json(created, 201)

    def _require_base_digest(self, request: dict, operation: str) -> bool:
        provided = str(request.get("base_revision_digest") or "")
        expected = self.runtime.work["revision"]["digest"]
        self.runtime.requests.append({
            "operation": operation,
            "provided_digest": provided,
            "expected_digest": expected,
        })
        if provided == expected:
            return True
        self._json({
            "error": "work.revision_conflict",
            "detail": {"revision_digest": expected},
        }, 409)
        return False

    def _next_revision(
        self, *, draft=None, accepted=None, undo_available=False, canvas=None,
    ):
        number = int(self.runtime.work["revision"]["number"]) + 1
        self.runtime.work = _work_detail(
            draft=(
                self.runtime.work["content"]["draft_question"]
                if draft is None else str(draft)
            ),
            revision_number=number,
            revision_digest=f"digest-work-{number}",
            accepted=(
                self.runtime.work["accepted_suggestions"]
                if accepted is None else accepted
            ),
            undo_available=undo_available,
            canvas=(self.runtime.work["content"]["canvas"] if canvas is None else canvas),
        )

    def _revise(self, request: dict):
        if self.config.canvas_save_result == "conflict":
            return self._json({
                "error": "work.revision_conflict",
                "detail": "This Work changed elsewhere.",
            }, 409)
        if self.config.canvas_save_result == "read-only":
            return self._json({
                "error": "work.read_only",
                "detail": "This Work has already begun planning.",
            }, 409)
        if self.config.canvas_save_result == "offline":
            self.close_connection = True
            return
        if not self._require_base_digest(request, "revise"):
            return
        content = request.get("content")
        if not isinstance(content, dict):
            return self._json({"error": "work.content_invalid"}, 400)
        canvas = content.get("canvas")
        if "draft_question" in content:
            self.runtime.requests[-1]["draft_question"] = content["draft_question"]
        if canvas is not None:
            if not isinstance(canvas, dict) or canvas.get("view") not in {
                    "note", "canvas"} or not isinstance(canvas.get("items"), list):
                return self._json({"error": "work.canvas_invalid"}, 400)
            self.runtime.requests[-1]["canvas"] = canvas
        self._next_revision(
            draft=content.get("draft_question"), canvas=canvas)
        return self._json(self.runtime.work)

    def _accept_suggestion(self, suggestion_id: str, request: dict):
        if suggestion_id != SUGGESTION["id"]:
            return self._json({"error": "work.suggestion_not_found"}, 404)
        if not self._require_base_digest(request, "accept_suggestion"):
            return
        if self.config.canvas_save_result == "conflict":
            return self._json({
                "error": "work.revision_conflict",
                "detail": "This Work changed elsewhere.",
            }, 409)
        if self.config.canvas_save_result == "read-only":
            return self._json({
                "error": "work.read_only",
                "detail": "This Work has already begun planning.",
            }, 409)
        if self.config.canvas_save_result == "offline":
            self.close_connection = True
            return
        self.runtime.prior_suggestion_work = json.loads(json.dumps(self.runtime.work))
        self._next_revision(
            accepted=[SUGGESTION],
            undo_available=True,
        )
        return self._json({"work": self.runtime.work, "undo_available": True})

    def _undo(self, request: dict):
        if not self._require_base_digest(request, "undo"):
            return
        if self.config.canvas_save_result == "conflict":
            return self._json({
                "error": "work.revision_conflict",
                "detail": "This Work changed elsewhere.",
            }, 409)
        if self.config.canvas_save_result == "read-only":
            return self._json({
                "error": "work.read_only",
                "detail": "This Work has already begun planning.",
            }, 409)
        if self.config.canvas_save_result == "offline":
            self.close_connection = True
            return
        if self.runtime.prior_suggestion_work is None:
            return self._json({"error": "work.undo_unavailable"}, 409)
        restored = self.runtime.prior_suggestion_work
        self._next_revision(
            draft=restored["content"]["draft_question"],
            accepted=restored["accepted_suggestions"],
        )
        self.runtime.prior_suggestion_work = None
        return self._json(self.runtime.work)

    def _asset(self, route: str):
        name = (
            "work.html"
            if route in ("/", "/work", "/work/", "/work-preview")
            else route.lstrip("/")
        )
        path = (WEB_ROOT / name).resolve()
        if WEB_ROOT.resolve() not in path.parents or not path.is_file():
            return self._send(b"not found", "text/plain", 404)
        return self._send(
            path.read_bytes(),
            CONTENT_TYPES.get(path.suffix, "application/octet-stream"),
        )


def _output_dir(raw: str | None) -> Path:
    if raw is None:
        return Path(tempfile.mkdtemp(prefix="agentos-work-proof-"))
    out = Path(raw).expanduser().resolve()
    repo = REPO_ROOT.resolve()
    if out == repo or repo in out.parents:
        raise SystemExit("proof output must be outside the repository")
    out.mkdir(parents=True, exist_ok=True)
    return out


def _layout_observation(page, viewport: str) -> dict:
    layout = page.evaluate("""() => ({
      overflow: document.documentElement.scrollWidth >
        document.documentElement.clientWidth,
      metaCopy: document.body.innerText.toLowerCase(),
      brand: (() => {
        const el = document.querySelector('.brand');
        if (!el) return null;
        const r = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        return {top:r.top, bottom:r.bottom, width:r.width, height:r.height,
          display:style.display, visibility:style.visibility,
          opacity:Number(style.opacity)};
      })(),
      fakeIconCount: document.querySelectorAll(
        '.brand-mark, .nav-glyph, .doc-glyph, .new-work-icon, '
        + '.agent-glyph, .handoff-glyph, .state-spinner, .vh-success-mark'
      ).length,
      compactActive: (() => {
        const el = document.querySelector('.compact-nav .active');
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return {visible:r.width > 0 && r.height > 0,
          boxShadow:getComputedStyle(el).boxShadow};
      })(),
      controls: [...document.querySelectorAll(
        'main button, main a, .app-header a, .compact-nav a')]
        .filter((el) => {
          const r = el.getBoundingClientRect();
          return r.width > 0 && r.height > 0;
        })
        .map((el) => {
          const r = el.getBoundingClientRect();
          return {
            name: el.getAttribute('aria-label') || el.textContent.trim(),
            width: Math.round(r.width),
            height: Math.round(r.height),
          };
        }),
    })""")
    failures = []
    if layout["overflow"]:
        failures.append("horizontal overflow")
    brand = layout["brand"]
    if (not brand or brand["display"] == "none"
            or brand["visibility"] == "hidden" or brand["opacity"] == 0
            or brand["width"] < 44 or brand["height"] < 44
            or brand["bottom"] <= 0):
        failures.append(f"Agent OS brand is not visibly available: {brand}")
    if layout["fakeIconCount"]:
        failures.append("surface still contains placeholder or CSS-drawn icons")
    for phrase in FORBIDDEN_COPY:
        if phrase in layout["metaCopy"]:
            failures.append(f"visible meta copy: {phrase}")
    if viewport == "mobile":
        compact_active = layout["compactActive"]
        if (not compact_active or not compact_active["visible"]
                or compact_active["boxShadow"] == "none"):
            failures.append(
                f"compact navigation lacks a visible selected tab: {compact_active}")
        short = [
            control for control in layout["controls"]
            if control["height"] < 44 or control["width"] < 44
        ]
        if short:
            failures.append(f"touch targets below 44px: {short}")
    return {"layout": layout, "failures": failures}


def _home_composer_observation(page, screenshot: Path | None = None) -> dict:
    """Prove Work opens list-first and the explicit add control is reversible."""
    button = page.locator("#new-work")
    composer = page.locator("#home-composer")
    draft = page.locator("#home-draft")
    initial_hidden = composer.is_hidden()
    initial_expanded = button.get_attribute("aria-expanded") == "false"

    button.click()
    opened = (
        composer.is_visible()
        and button.get_attribute("aria-expanded") == "true"
        and page.evaluate("document.activeElement?.id") == "home-draft"
    )
    if screenshot is not None:
        page.screenshot(path=str(screenshot), full_page=False)
    draft.fill("Browser proof draft")
    button.click()
    closed = (
        composer.is_hidden()
        and button.get_attribute("aria-expanded") == "false"
        and page.evaluate("document.activeElement?.id") == "new-work"
    )
    button.click()
    preserved = (
        draft.input_value() == "Browser proof draft"
        and page.evaluate("document.activeElement?.id") == "home-draft"
    )
    draft.fill("")
    button.click()
    failures = []
    if not initial_hidden:
        failures.append("Work composer is open before New Work is requested")
    if not initial_expanded:
        failures.append("New Work does not expose its collapsed state")
    if not opened:
        failures.append("New Work does not reveal and focus the composer")
    if not closed:
        failures.append("Close does not hide the composer and restore focus")
    if not preserved:
        failures.append("Closing the composer loses the unsent draft")
    return {
        "initial_hidden": initial_hidden,
        "initial_expanded": initial_expanded,
        "opened": opened,
        "closed": closed,
        "draft_preserved": preserved,
        "failures": failures,
        "passed": not failures,
    }


def _approval_specification_observation(page) -> dict:
    expected = BUILD_DETAIL["approval_specification"]
    failures = []
    section = page.locator(".build-action")
    choices = section.locator(".decision-options")
    specification = section.locator(".approval-specification")
    if specification.count() != 1:
        failures.append("approval specification missing")
        return {"failures": failures, "passed": False}
    if not page.evaluate(
        "(nodes) => Boolean(nodes[0].compareDocumentPosition(nodes[1]) & Node.DOCUMENT_POSITION_FOLLOWING)",
        [specification.element_handle(), choices.element_handle()],
    ):
        failures.append("approval specification is not before choices")
    if not page.locator(".approval-specification-disclosure").is_visible():
        failures.append("approval specification disclosure missing")
    elif page.locator(".approval-specification-disclosure").get_attribute("open") is not None:
        failures.append("approval specification is expanded before the owner asks for it")
    page.locator(".approval-specification-disclosure > summary").click()
    visible = specification.inner_text()
    required = [
        expected["outcome"],
        *expected["included_scope"],
        *expected["excluded_scope"],
        *expected["success_criteria"],
        *expected["writable_paths"],
        *[argument for command in expected["verification_commands"]
          for argument in command],
        "Checks that must pass", "Network access", "Not allowed",
        "Expected duration", "1800 seconds", "watchdog only",
        "Maximum files", "6",
        "Maximum diff lines", "1200", "Approval digest",
        BUILD_DETAIL["proof"]["mission_digest"], "Planned base commit",
        BUILD_DETAIL["proof"]["base_commit"],
    ]
    for value in required:
        if str(value) not in visible:
            failures.append(f"approval content missing: {value}")
    revise = page.locator('[data-decision-choice="revise"]')
    revise.focus()
    page.keyboard.press("Enter")
    if not page.locator("#build-revision").is_visible():
        failures.append("decision button did not activate from keyboard")
    last = section.locator("code").last
    last.scroll_into_view_if_needed()
    if not last.is_visible():
        failures.append("complete specification is not reachable")
    return {"failures": failures, "passed": not failures}


def _proof_spine_observation(page, record=BUILD_DETAIL) -> dict:
    expected = [
        "Requested outcome", "Build specification", "Verification",
        "Independent review", "Delivery", "Merge", "Deploy",
        "Unresolved risk",
    ]
    stages = page.locator("[data-proof-stage]")
    titles = [
        stages.nth(index).locator("h3").inner_text()
        for index in range(stages.count())
    ]
    failures = []
    if titles != expected:
        failures.append(f"proof stages out of order: {titles!r}")
    status_labels = {
        "confirmed": "Confirmed",
        "failed": "Failed",
        "not_applicable": "Not applicable",
        "not_recorded": "Not recorded yet",
    }
    for index, stage in enumerate(record.get("proof_spine") or []):
        if index >= stages.count():
            break
        rendered = stages.nth(index)
        expected_status = f"Status: {status_labels[stage['status']]}"
        if expected_status not in rendered.inner_text():
            failures.append(
                f"{stage['key']} missing status {expected_status!r}")
        for value in (
            stage.get("summary"),
            *(stage.get("unresolved_work") or []),
            *(stage.get("residual_risk") or []),
        ):
            if value and str(value) not in rendered.inner_text():
                failures.append(
                    f"{stage['key']} missing proof text: {value}")
        for value in stage.get("missing_evidence") or []:
            if f"{value} is not recorded yet." not in rendered.inner_text():
                failures.append(
                    f"{stage['key']} missing evidence text: {value}")
        if stage.get("url"):
            link = rendered.locator(f'a[href="{stage["url"]}"]')
            if link.count() != 1:
                failures.append(
                    f"{stage['key']} missing delivered-change URL")
        specification = stage.get("specification")
        if specification:
            disclosure = rendered.locator(".proof-disclosure")
            if disclosure.count() != 1:
                failures.append(
                    f"{stage['key']} missing specification disclosure")
            else:
                is_open = disclosure.evaluate("node => node.open")
                if is_open:
                    failures.append(
                        f"{stage['key']} disclosure starts open")
                summary = disclosure.locator("summary")
                summary.focus()
                page.keyboard.press("Enter")
                if not disclosure.evaluate("node => node.open"):
                    failures.append(
                        f"{stage['key']} disclosure did not open from keyboard")
                disclosed = disclosure.inner_text()
                for value in (
                    specification.get("approval_digest"),
                    specification.get("base_commit"),
                ):
                    if value and str(value) not in disclosed:
                        failures.append(
                            f"{stage['key']} disclosure missing {value}")
                page.keyboard.press("Enter")
                if disclosure.evaluate("node => node.open"):
                    failures.append(
                        f"{stage['key']} disclosure did not close from keyboard")
    if page.get_by_role(
            "heading", name="Proof", exact=True).count() != 1:
        failures.append("Proof section is missing or duplicated")
    if page.get_by_role(
            "heading", name="Current activity", exact=True).count() != 0:
        failures.append("Current activity section must not be rendered")
    if stages.count():
        stages.last.scroll_into_view_if_needed()
        if not stages.last.is_visible():
            failures.append("final Proof stage is not reachable")
    overflow = page.evaluate(
        "document.documentElement.scrollWidth - "
        "document.documentElement.clientWidth")
    if overflow:
        failures.append(f"Proof page horizontal overflow: {overflow}")
    return {"titles": titles, "overflow": overflow, "failures": failures}


def _long_content_overflow_observation(page, base: str) -> dict:
    observations = []
    failures = []
    for width in (390, 320):
        page.set_viewport_size({"width": width, "height": 844})
        page.goto(
            base + "/work-preview#/builds/M-WORK-1",
            wait_until="networkidle",
        )
        page.get_by_role(
            "heading", name=BUILD_DETAIL["title"], exact=True,
        ).wait_for()
        measurement = page.evaluate("""(revision) => {
          const goal = document.querySelector(".build-goal");
          const proof = [...document.querySelectorAll("[data-proof-stage]")]
            .find((stage) => stage.textContent.includes(revision));
          return {
            width: document.documentElement.clientWidth,
            pageOverflow: document.documentElement.scrollWidth
              - document.documentElement.clientWidth,
            goalOverflow: goal ? goal.scrollWidth - goal.clientWidth : null,
            proofOverflow: proof ? proof.scrollWidth - proof.clientWidth : null,
            goalContainsRevision: Boolean(
              goal && goal.textContent.includes(revision)),
            proofContainsRevision: Boolean(proof),
          };
        }""", LONG_REVISION)
        observations.append(measurement)
        if measurement["width"] != width:
            failures.append(
                f"{width}px hash proof used {measurement['width']}px viewport")
        if not measurement["goalContainsRevision"]:
            failures.append(f"{width}px Build goal is missing realistic hash")
        if not measurement["proofContainsRevision"]:
            failures.append(f"{width}px Proof stage is missing realistic hash")
        for key in ("pageOverflow", "goalOverflow", "proofOverflow"):
            if measurement[key] not in (0, None):
                failures.append(
                    f"{width}px {key} is {measurement[key]}px")
    return {
        "viewports": observations,
        "failures": failures,
        "passed": not failures,
    }


def _exercise_live_contract(
    page, label: str, note_screenshot: Path, canvas_screenshot: Path,
    server: FixtureServer,
) -> dict:
    page.get_by_role(
        "button",
        name="Research/backfill quality mode ANOTHER-REPOSITORY edited 12 min ago",
        exact=True,
    ).click()
    page.get_by_role(
        "heading", name="Research/backfill quality mode", exact=True,
    ).wait_for()
    overview_deduplicated = (
        page.locator(".note-title").inner_text()
        == "Research/backfill quality mode"
        and page.get_by_role(
            "heading", name="What we’re working on", exact=True,
        ).count() == 0
        and page.get_by_role(
            "heading", name="Where", exact=True,
        ).count() == 0
    )
    note_layout = _layout_observation(page, label)
    page.screenshot(path=str(note_screenshot), full_page=False)
    page.get_by_role("button", name="Canvas", exact=True).click()
    page.locator(".canvas-shell").wait_for()
    canvas_layout = _layout_observation(page, label)
    canvas = page.locator(".work-canvas").bounding_box()
    cards = [
        page.locator(".canvas-item").nth(index).bounding_box()
        for index in range(page.locator(".canvas-item").count())
    ]
    visible_help = page.locator(".canvas-help:visible").inner_text()
    if label == "mobile":
        canvas_readable = (
            bool(canvas)
            and all(card for card in cards)
            and all(
                card["x"] >= canvas["x"]
                and card["x"] + card["width"]
                <= canvas["x"] + canvas["width"] + 1
                for card in cards
            )
            and all(
                cards[index]["y"] < cards[index + 1]["y"]
                for index in range(len(cards) - 1)
            )
            and visible_help
            == "Cards are shown in reading order. "
               "Arrange this Canvas on a larger screen."
        )
    else:
        canvas_readable = (
            bool(canvas)
            and all(card for card in cards)
            and visible_help.startswith("Select an item and use the arrow keys")
        )
    page.screenshot(path=str(canvas_screenshot), full_page=False)
    page.get_by_role("button", name="Note", exact=True).click()
    page.locator(".note-document").wait_for()
    question = page.get_by_role(
        "textbox", name="Add context to this Work", exact=True)
    question.fill("Keep this saved draft across reload")
    page.get_by_role(
        "button", name="Save context to this Work", exact=True).click()
    page.get_by_text("Saved with this Work.", exact=True).wait_for()
    page.reload(wait_until="networkidle")
    question = page.get_by_role(
        "textbox", name="Add context to this Work", exact=True)
    draft_reloaded = (
        question.input_value() == "Keep this saved draft across reload"
    )

    page.locator("#keep-working").click()
    note_keep_working = page.evaluate(
        "document.activeElement?.id") == "note-question"
    page.get_by_role("button", name="Use", exact=True).click()
    page.locator("#announcement").filter(
        has_text="Suggestion added to this Work.",
    ).wait_for()
    suggestion_used = (
        page.get_by_role(
            "heading", name="Accepted context", exact=True).count() == 1
        and page.get_by_text(SUGGESTION["text"], exact=True).count() == 1
        and server.runtime.requests[-1]["operation"] == "accept_suggestion"
        and server.runtime.requests[-1]["provided_digest"]
        == server.runtime.requests[-1]["expected_digest"]
    )
    page.get_by_role(
        "button", name="Undo suggestion", exact=True).click()
    page.get_by_text(
        "Suggestion removed from this Work.", exact=True).wait_for()
    suggestion_undone = (
        page.get_by_role("button", name="Use", exact=True).count() == 1
        and page.get_by_role(
            "heading", name="Accepted context", exact=True).count() == 0
        and server.runtime.requests[-1]["operation"] == "undo"
        and server.runtime.requests[-1]["provided_digest"]
        == server.runtime.requests[-1]["expected_digest"]
    )

    question = page.get_by_role(
        "textbox", name="Add context to this Work", exact=True)
    question.fill("Bind this final saved draft to planning")
    handle = page.get_by_role("button", name="Handle it", exact=True)
    handle.click()
    dialog = page.get_by_role("dialog", name="Ready to plan this Build?", exact=True)
    dialog.wait_for()
    revision_copy_bound = (
        f"Work revision {server.runtime.work['revision']['number']}"
        in dialog.inner_text()
        and "including its saved draft and accepted context"
        in dialog.inner_text()
    )
    dialog.get_by_role(
        "button", name="Start planning", exact=True).click()
    page.get_by_role(
        "heading", name="Planning is queued", exact=True).wait_for()
    queued_rendered = True
    page.get_by_role(
        "heading", name="Planning your Build", exact=True).wait_for()
    running_rendered = True
    page.get_by_role(
        "heading", name="Planning needs your answer", exact=True).wait_for()
    question_rendered = page.get_by_text(
        "1. Which live-quality checks must remain unchanged?",
        exact=False,
    ).count() == 1
    question_layout = {
        "overflow": page.evaluate(
            "document.documentElement.scrollWidth - "
            "document.documentElement.clientWidth"),
        "send_height": page.locator(
            "#submit-planning-answer").bounding_box()["height"],
    }
    planning_reads_before_reload = server.runtime.planning_job_reads

    page.reload(wait_until="networkidle")
    page.get_by_role(
        "heading", name="Planning needs your answer", exact=True).wait_for()
    conversation_reloaded = (
        server.runtime.conversation_reads >= 2
        and server.runtime.planning_job_reads > planning_reads_before_reload
    )
    planning_answer = page.get_by_role(
        "textbox", name="Your answer", exact=True)
    planning_answer.fill(
        "Keep every live-quality check unchanged; keep research mode explicit."
    )
    page.get_by_role(
        "button", name="Send answer", exact=True).click()
    page.get_by_text(
        "Your answer could not be sent. It remains here so you can correct or retry it.",
        exact=True,
    ).wait_for()
    reply_failure_preserved = (
        planning_answer.input_value()
        == "Keep every live-quality check unchanged; keep research mode explicit."
        and server.runtime.reply_attempts == 1
    )
    page.get_by_role(
        "button", name="Send answer", exact=True).click()
    page.get_by_role(
        "heading", name="Ship the Work product", exact=True).wait_for()
    planning_routed = page.url.endswith("#/builds/M-WORK-1")
    planning_reply = next(
        (
            row for row in reversed(server.runtime.requests)
            if row.get("operation") == "planning_reply"
        ),
        {},
    )
    reply_bound = (
        planning_reply.get("conversation_id") == "C-PROOF-1"
        and planning_reply.get("message")
        == "Keep every live-quality check unchanged; keep research mode explicit."
        and server.runtime.reply_job_reads >= 2
    )
    proof_visible = (
        page.get_by_text("sha256:browser-proof", exact=True).count() >= 1
        and page.get_by_text("abc123browserproof", exact=True).count() >= 1
    )
    approval_visible = (
        page.get_by_role(
            "heading", name="Review the Build specification", exact=True,
        ).count() == 1
        and page.locator('[data-decision-choice="approve"]').count() == 1
    )
    page.locator('[data-decision-choice="revise"]').click()
    revision_answer = page.get_by_role(
        "textbox", name="What should change?", exact=True,
    )
    revision_answer.wait_for()
    revision_answer.fill(
        "Use the new Work surface and bind the current canonical base."
    )
    page.get_by_role(
        "button", name="Send revision", exact=True,
    ).click()
    page.get_by_role(
        "heading", name="Ship the Work product", exact=True,
    ).wait_for()
    revision_direction_before_decision = (
        server.runtime.decision_answers == 0
        and server.runtime.start_requests == 0
        and server.runtime.requests[-1]["operation"] == "planning_reply"
        and server.runtime.requests[-1]["message"]
        == "Use the new Work surface and bind the current canonical base."
    )
    page.locator('[data-decision-choice="approve"]').click()
    page.get_by_role(
        "heading", name="Recovery: Retry Build", exact=True).wait_for()
    recovery_layout = {
        "overflow": page.evaluate(
            "document.documentElement.scrollWidth - "
            "document.documentElement.clientWidth"),
        "retry_height": page.locator(
            "#build-recovery-action").bounding_box()["height"],
    }
    partial_failure_truthful = (
        server.runtime.decision_answers == 1
        and server.runtime.start_requests == 1
        and not server.runtime.running
        and page.get_by_text(
            "Try starting the Build again.", exact=False,
        ).count() == 1
    )
    page.get_by_role(
        "button", name="Retry Build", exact=True).click()
    page.get_by_text("Execution is running.", exact=True).wait_for()
    start_only_recovery = (
        server.runtime.decision_answers == 1
        and server.runtime.start_requests == 2
        and server.runtime.running
        and page.get_by_role(
            "heading", name="Recovery: Retry Build", exact=True,
        ).count() == 0
    )
    handle_request = next(
        (
            row for row in reversed(server.runtime.requests)
            if row.get("operation") == "handle"
        ),
        {},
    )
    handle_digest_bound = (
        server.runtime.handled_work[-1:] == [{
            "work_id": "idea-I-WORK-1",
            "revision_digest": server.runtime.work["revision"]["digest"],
        }]
        and handle_request.get("provided_digest")
        == handle_request.get("expected_digest")
    )
    return {
        "draft_reloaded": draft_reloaded,
        "overview_deduplicated": overview_deduplicated,
        "note_layout": note_layout,
        "canvas_layout": canvas_layout,
        "canvas_readable": canvas_readable,
        "note_keep_working": note_keep_working,
        "suggestion_used": suggestion_used,
        "suggestion_undone": suggestion_undone,
        "revision_copy_bound": revision_copy_bound,
        "handle_digest_bound": handle_digest_bound,
        "queued_rendered": queued_rendered,
        "running_rendered": running_rendered,
        "question_rendered": question_rendered,
        "question_layout": question_layout,
        "conversation_reloaded": conversation_reloaded,
        "reply_failure_preserved": reply_failure_preserved,
        "reply_bound": reply_bound,
        "proof_visible": proof_visible,
        "approval_visible": approval_visible,
        "revision_direction_before_decision": revision_direction_before_decision,
        "partial_failure_truthful": partial_failure_truthful,
        "recovery_layout": recovery_layout,
        "start_only_recovery": start_only_recovery,
        "request_counts": {
            "planning_job_reads": server.runtime.planning_job_reads,
            "reply_job_reads": server.runtime.reply_job_reads,
            "conversation_reads": server.runtime.conversation_reads,
            "decision_answers": server.runtime.decision_answers,
            "start_requests": server.runtime.start_requests,
        },
        "passed": (
            draft_reloaded and overview_deduplicated and canvas_readable
            and note_keep_working and suggestion_used
            and suggestion_undone and revision_copy_bound
            and handle_digest_bound and queued_rendered and running_rendered
            and question_rendered and question_layout["overflow"] == 0
            and question_layout["send_height"] >= 44
            and conversation_reloaded and reply_failure_preserved and reply_bound
            and planning_routed and proof_visible and approval_visible
            and revision_direction_before_decision
            and partial_failure_truthful and recovery_layout["overflow"] == 0
            and recovery_layout["retry_height"] >= 44
            and start_only_recovery
        ),
        "planning_routed": planning_routed,
    }


def _exercise_edge_contracts(page, base: str, server: FixtureServer) -> dict:
    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview?harness-state=conversation"
        "#/work/idea-I-WORK-1",
        wait_until="domcontentloaded",
    )
    page.get_by_role("button", name="Handle it", exact=True).click()
    page.get_by_role(
        "dialog", name="Ready to plan this Build?", exact=True,
    ).get_by_role("button", name="Start planning", exact=True).click()
    page.get_by_role(
        "heading", name="Planning needs your answer", exact=True,
    ).wait_for()
    conversation_resume = (
        page.url.endswith("#/builds/planning/conversation/C-PROOF-1")
        and server.runtime.conversation_reads >= 1
    )

    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview?harness-state=ambiguous-reply"
        "#/builds/planning/conversation/C-PROOF-1",
        wait_until="domcontentloaded",
    )
    page.get_by_role(
        "heading", name="Planning needs your answer", exact=True,
    ).wait_for()
    page.get_by_role(
        "textbox", name="Your answer", exact=True,
    ).fill("Keep live checks unchanged.")
    page.get_by_role(
        "button", name="Send answer", exact=True,
    ).click()
    page.get_by_role(
        "heading", name="Ship the Work product", exact=True,
    ).wait_for()
    ambiguous_reply_reconciled = (
        server.runtime.reply_attempts == 1
        and server.runtime.ambiguous_reply_enqueued
        and server.runtime.reply_job_reads >= 2
    )

    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview?harness-state=answered-stale"
        "#/builds/planning/job/J-PROOF-HANDOFF",
        wait_until="domcontentloaded",
    )
    page.get_by_role(
        "heading", name="Your answer is recorded", exact=True,
    ).wait_for()
    answered_stale_safe = (
        page.get_by_role("textbox", name="Your answer", exact=True).count() == 0
        and page.get_by_role("button", name="Send answer", exact=True).count() == 0
        and page.get_by_role(
            "button", name="Check for Build", exact=True,
        ).count() == 1
    )

    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview?harness-state=stuck"
        "#/builds/planning/job/J-STUCK",
        wait_until="domcontentloaded",
    )
    page.get_by_role(
        "heading", name="Planning your Build", exact=True,
    ).wait_for()
    stale_reads = server.runtime.planning_job_reads
    page.goto(
        base + "/work-preview#/builds",
        wait_until="domcontentloaded",
    )
    page.get_by_role("heading", name="Builds", exact=True).wait_for()
    page.wait_for_timeout(1300)
    stale_route_safe = (
        page.url.endswith("#/builds")
        and server.runtime.planning_job_reads == stale_reads
    )

    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview?harness-state=note-race-success"
        "#/work/idea-I-WORK-1",
        wait_until="domcontentloaded",
    )
    note_success_held = server.runtime.note_route_started.wait(timeout=2)
    page.evaluate("location.hash = '#/builds'")
    page.get_by_role("heading", name="Builds", exact=True).wait_for()
    note_loading_left_builds = (
        page.get_by_text("Loading Work…", exact=True).count() == 0
    )
    server.runtime.note_route_release.set()
    note_success_completed = server.runtime.note_route_completed.wait(timeout=2)
    page.wait_for_timeout(100)
    note_to_builds_stale_success_safe = (
        note_success_held
        and note_success_completed
        and note_loading_left_builds
        and page.url.endswith("#/builds")
        and page.title() == "Builds · Agent OS"
        and page.get_by_role("heading", name="Builds", exact=True).count() == 1
        and page.get_by_role(
            "heading", name=WORK_SUMMARY["title"], exact=True,
        ).count() == 0
        and page.locator(
            '[data-product-nav="builds"][aria-current="page"]',
        ).count() >= 1
    )

    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview?harness-state=note-race-error"
        "#/work/idea-I-WORK-1",
        wait_until="domcontentloaded",
    )
    note_error_held = server.runtime.note_route_started.wait(timeout=2)
    page.evaluate("location.hash = '#/'")
    page.locator("#new-work").wait_for()
    note_loading_left_home = (
        page.get_by_text("Loading Work…", exact=True).count() == 0
    )
    server.runtime.note_route_release.set()
    note_error_completed = server.runtime.note_route_completed.wait(timeout=2)
    page.wait_for_timeout(100)
    note_to_home_stale_error_safe = (
        note_error_held
        and note_error_completed
        and note_loading_left_home
        and page.url.endswith("#/")
        and page.title() == "Work · Agent OS"
        and page.locator("#new-work").count() == 1
        and page.locator(".work-not-found").count() == 0
        and page.get_by_text(
            "This Work could not be refreshed.", exact=False,
        ).count() == 0
    )

    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview?harness-state=note-cached-race-error"
        "#/work/idea-I-WORK-1",
        wait_until="domcontentloaded",
    )
    page.get_by_role(
        "heading", name=WORK_SUMMARY["title"], exact=True,
    ).wait_for()
    page.evaluate("location.hash = '#/builds'")
    page.get_by_role("heading", name="Builds", exact=True).wait_for()
    page.evaluate("location.hash = '#/work/idea-I-WORK-1'")
    cached_note_error_held = server.runtime.note_route_started.wait(timeout=2)
    page.evaluate("location.hash = '#/'")
    page.locator("#new-work").wait_for()
    server.runtime.note_route_release.set()
    cached_note_error_completed = server.runtime.note_route_completed.wait(timeout=2)
    page.wait_for_timeout(100)
    cached_note_to_home_stale_error_safe = (
        cached_note_error_held
        and cached_note_error_completed
        and page.url.endswith("#/")
        and page.title() == "Work · Agent OS"
        and page.locator("#new-work").count() == 1
        and page.get_by_role(
            "heading", name=WORK_SUMMARY["title"], exact=True,
        ).count() == 0
        and page.get_by_text(
            "This Work could not be refreshed.", exact=False,
        ).count() == 0
    )

    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview?harness-state=library-race-success#/library/knowledge",
        wait_until="domcontentloaded",
    )
    library_success_held = server.runtime.library_route_started.wait(timeout=2)
    page.evaluate("location.hash = '#/work/idea-I-WORK-1'")
    page.get_by_role(
        "heading", name=WORK_SUMMARY["title"], exact=True,
    ).wait_for()
    library_loading_left_note = (
        page.get_by_text("Loading Knowledge…", exact=True).count() == 0
    )
    server.runtime.library_route_release.set()
    library_success_completed = server.runtime.library_route_completed.wait(timeout=2)
    page.wait_for_timeout(100)
    library_to_note_stale_success_safe = (
        library_success_held
        and library_success_completed
        and library_loading_left_note
        and page.url.endswith("#/work/idea-I-WORK-1")
        and page.title() == f"{WORK_SUMMARY['title']} · Work · Agent OS"
        and page.get_by_role(
            "heading", name=WORK_SUMMARY["title"], exact=True,
        ).count() == 1
        and page.get_by_role("heading", name="Library", exact=True).count() == 0
        and page.locator(".knowledge-card").count() == 0
    )

    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview?harness-state=library-race-error#/library/knowledge",
        wait_until="domcontentloaded",
    )
    library_error_held = server.runtime.library_route_started.wait(timeout=2)
    page.evaluate("location.hash = '#/work/idea-I-WORK-1'")
    page.get_by_role(
        "heading", name=WORK_SUMMARY["title"], exact=True,
    ).wait_for()
    server.runtime.library_route_release.set()
    library_error_completed = server.runtime.library_route_completed.wait(timeout=2)
    page.wait_for_timeout(100)
    library_to_note_stale_error_safe = (
        library_error_held
        and library_error_completed
        and page.url.endswith("#/work/idea-I-WORK-1")
        and page.title() == f"{WORK_SUMMARY['title']} · Work · Agent OS"
        and page.get_by_role(
            "heading", name=WORK_SUMMARY["title"], exact=True,
        ).count() == 1
        and page.locator("#retry-library").count() == 0
        and page.get_by_text(
            "Knowledge could not be loaded.", exact=True,
        ).count() == 0
    )

    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview?harness-state=long-planning"
        "#/builds/planning/job/J-STUCK",
        wait_until="domcontentloaded",
    )
    page.get_by_role(
        "heading", name="Ship the Work product", exact=True,
    ).wait_for(timeout=15000)
    long_planning_completed = (
        server.runtime.planning_job_reads == 2
        and page.url.endswith("#/builds/M-WORK-1")
    )

    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview?harness-state=over-ceiling"
        "#/builds/planning/job/J-STUCK",
        wait_until="domcontentloaded",
    )
    page.get_by_role(
        "button", name="Check again", exact=True,
    ).wait_for()
    reads_at_pause = server.runtime.planning_job_reads
    page.wait_for_timeout(1300)
    over_ceiling_paused = (
        server.runtime.planning_job_reads == reads_at_pause
        and page.get_by_text(
            "Automatic checks paused to avoid an endless background loop.",
            exact=True,
        ).count() == 1
    )
    page.get_by_role(
        "button", name="Check again", exact=True,
    ).click()
    page.get_by_role(
        "button", name="Check again", exact=True,
    ).wait_for()
    reads_after_manual_check = server.runtime.planning_job_reads
    page.wait_for_timeout(5500)
    over_ceiling_check_again = (
        reads_after_manual_check == reads_at_pause + 1
        and server.runtime.planning_job_reads == reads_after_manual_check
        and page.get_by_text(
            "Automatic checks paused to avoid an endless background loop.",
            exact=True,
        ).count() == 1
    )

    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview?harness-state=queued-start"
        "#/builds/M-WORK-1",
        wait_until="domcontentloaded",
    )
    page.locator('[data-decision-choice="approve"]').click()
    page.get_by_role(
        "heading", name="Approved — waiting to start", exact=True,
    ).wait_for()
    queued_start_truth = (
        server.runtime.decision_answers == 1
        and server.runtime.start_requests == 1
        and page.locator(".build-state", has_text="Waiting to start").count() == 1
        and page.get_by_text(
            "Approval recorded. This Build is waiting to start.",
            exact=True,
        ).count() == 1
        and page.get_by_text(re.compile(r"queued:|engine .* capacity")).count() == 0
        and page.locator("#retry-start").count() == 0
    )

    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview?harness-state=recovery-200"
        "#/builds/M-WORK-1",
        wait_until="domcontentloaded",
    )
    page.locator('[data-decision-choice="approve"]').click()
    page.get_by_role(
        "heading", name="Recovery: Retry Build", exact=True).wait_for()
    recovery_response_truth = (
        page.get_by_text(
            "Approval recorded. This Build needs attention before it can start.",
            exact=True,
        ).count() == 1
        and page.get_by_text(
            "Approval recorded and execution started.",
            exact=True,
        ).count() == 0
    )

    server.runtime = FixtureRuntime(server.config)
    page.goto(
        base + "/work-preview#/builds/planning/job/J-PERMANENT",
        wait_until="domcontentloaded",
    )
    page.get_by_role(
        "heading", name="Planning could not finish", exact=True,
    ).wait_for()
    non_retryable_error = (
        page.get_by_role(
            "button", name="Try planning again", exact=True,
        ).count() == 0
        and page.get_by_role(
            "button", name="Back to Builds", exact=True,
        ).count() == 1
    )

    return {
        "conversation_resume": conversation_resume,
        "ambiguous_reply_reconciled": ambiguous_reply_reconciled,
        "answered_stale_safe": answered_stale_safe,
        "stale_route_safe": stale_route_safe,
        "note_to_builds_stale_success_safe": (
            note_to_builds_stale_success_safe),
        "note_to_home_stale_error_safe": note_to_home_stale_error_safe,
        "cached_note_to_home_stale_error_safe": (
            cached_note_to_home_stale_error_safe),
        "library_to_note_stale_success_safe": (
            library_to_note_stale_success_safe),
        "library_to_note_stale_error_safe": library_to_note_stale_error_safe,
        "long_planning_completed": long_planning_completed,
        "over_ceiling_paused": over_ceiling_paused,
        "over_ceiling_check_again": over_ceiling_check_again,
        "queued_start_truth": queued_start_truth,
        "recovery_response_truth": recovery_response_truth,
        "non_retryable_error": non_retryable_error,
        "passed": all((
            conversation_resume,
            ambiguous_reply_reconciled,
            answered_stale_safe,
            stale_route_safe,
            note_to_builds_stale_success_safe,
            note_to_home_stale_error_safe,
            cached_note_to_home_stale_error_safe,
            library_to_note_stale_success_safe,
            library_to_note_stale_error_safe,
            long_planning_completed,
            over_ceiling_paused,
            over_ceiling_check_again,
            queued_start_truth,
            recovery_response_truth,
            non_retryable_error,
        )),
    }


def _state_matrix(page, base: str, viewport: str) -> dict:
    expectations = {
        "loading": {
            "#/": "Loading Work…",
            "#/builds": "Loading Builds…",
            "#/library/knowledge": "Loading Knowledge…",
        },
        "empty": {
            "#/": "No Work yet",
            "#/builds": "No Builds yet",
            "#/library/knowledge": "Nothing in Library yet",
        },
        "error": {
            "#/": "Work could not be loaded.",
            "#/builds": "Builds could not be loaded.",
            "#/library/knowledge": "Knowledge could not be loaded.",
        },
    }
    failures = []
    for state, routes in expectations.items():
        for route, copy in routes.items():
            wait_until = "domcontentloaded" if state == "loading" else "networkidle"
            page.goto(
                f"{base}/work-preview?harness-state={state}{route}",
                wait_until=wait_until,
            )
            copy_locator = page.get_by_text(copy, exact=True)
            try:
                copy_locator.wait_for(timeout=1200)
            except Exception:
                failures.append(f"{state} {route}: missing {copy}")
            failures.extend(_layout_observation(page, viewport)["failures"])
            if state == "loading":
                page.wait_for_load_state("networkidle")
    for route in ("#/", "#/builds", "#/library/knowledge"):
        page.goto(
            f"{base}/work-preview?harness-state=long{route}",
            wait_until="networkidle",
        )
        failures.extend(_layout_observation(page, viewport)["failures"])
    return {"failures": failures, "passed": not failures}


def _intent_trace_observation(page) -> dict:
    failures = []
    trace = page.locator(".intent-trace")
    proof = page.locator("#proof-title")
    if trace.count() != 1:
        return {"failures": ["Intent trace is missing"], "passed": False}
    if not page.evaluate(
        "(nodes) => Boolean(nodes[0].compareDocumentPosition(nodes[1]) & Node.DOCUMENT_POSITION_FOLLOWING)",
        [trace.element_handle(), proof.element_handle()],
    ):
        failures.append("Intent trace is not before the generic Proof section")
    visible = trace.inner_text()
    for copy in (
        "Intent trace", "Incomplete", "1 acceptance criterion",
        "Mission-level evidence only",
        "Only mission-level evidence is linked; this does not prove the criterion by itself.",
        "Missing links remain missing; activity is not treated as proof.",
    ):
        if copy not in visible:
            failures.append(f"Intent trace copy missing: {copy}")

    interpretation = trace.locator(
        "details", has=page.get_by_text("Recorded interpretation", exact=True)
    ).first
    interpretation.locator("summary").focus()
    page.keyboard.press("Enter")
    if not interpretation.get_by_text("Ship the Work product.", exact=True).is_visible():
        failures.append("Recorded interpretation did not open from the keyboard")
    source = interpretation.get_by_role("link", name="Source Work", exact=True)
    if source.count() != 1 or source.get_attribute("href") != "/operator#node-I-WORK-1":
        failures.append("Intent source does not link to its recorded graph artifact")

    affected = trace.locator(
        "details", has=page.get_by_text("Affected files", exact=True)
    ).first
    affected.locator("summary").click()
    if not affected.get_by_text("agentos/web/work.js", exact=True).first.is_visible():
        failures.append("Affected files disclosure does not reveal recorded paths")

    missing = trace.locator(
        "details", has=page.get_by_text("Missing links", exact=True)
    ).first
    missing.locator("summary").click()
    if not missing.get_by_text("criterion-specific evidence", exact=True).is_visible():
        failures.append("Missing links disclosure does not reveal criterion gaps")
    trace.scroll_into_view_if_needed()
    return {"failures": failures, "passed": not failures}


def _work_status_observation(page, base: str, viewport: str) -> dict:
    page.goto(
        f"{base}/work-preview?harness-state=work-statuses#/",
        wait_until="networkidle",
    )
    failures = _layout_observation(page, viewport)["failures"]
    rows = page.locator("[data-work-id]")
    initial_visible_count = 3
    if rows.count() != initial_visible_count:
        failures.append(
            f"expected {initial_visible_count} initial status rows, "
            f"found {rows.count()}")
    else:
        older = page.locator("#older-work")
        if older.count() != 1:
            failures.append("status list lacks its first Load older Work action")
        else:
            older.click()
            try:
                page.wait_for_function(
                    "count => "
                    "document.querySelectorAll('[data-work-id]').length === count "
                    "&& document.activeElement?.id === 'older-work'",
                    arg=6,
                    timeout=2000,
                )
            except Exception:
                failures.append(
                    "first Load older Work action did not reveal three rows "
                    "and retain focus")

        older = page.locator("#older-work")
        if older.count() != 1:
            failures.append("status list lacks its final Load older Work action")
        else:
            older.click()
            final_focus_id = WORK_STATUS_SUMMARIES[6]["work_id"]
            try:
                page.wait_for_function(
                    "({ count, workId }) => "
                    "document.querySelectorAll('[data-work-id]').length === count "
                    "&& document.activeElement?.dataset?.workId === workId",
                    arg={
                        "count": len(WORK_STATUS_SUMMARIES),
                        "workId": final_focus_id,
                    },
                    timeout=2000,
                )
            except Exception:
                failures.append(
                    "final Load older Work action did not reveal all rows "
                    "and focus the first new row")

    if rows.count() != len(WORK_STATUS_SUMMARIES):
        failures.append(
            f"expected {len(WORK_STATUS_SUMMARIES)} revealed status rows, "
            f"found {rows.count()}")
    minimum_height = 76 if viewport == "mobile" else 72
    for record in WORK_STATUS_SUMMARIES:
        row = page.locator(
            f'[data-work-id="{record["work_id"]}"]')
        if row.count() != 1:
            failures.append(f'missing status row: {record["status"]}')
            continue
        box = row.bounding_box()
        if not box or box["height"] < minimum_height:
            failures.append(
                f'{record["status"]} row is shorter than {minimum_height}px')
        status = row.locator(".work-row-status")
        if record["status"] not in CHIP_STATUSES:
            if status.count():
                failures.append(
                    f'quiet {record["status"]} row renders redundant status')
        else:
            if status.count() != 1:
                failures.append(
                    f'{record["status"]} row lacks one visible status')
            elif (
                status.inner_text().strip() != record["status_label"]
                or status.get_attribute("data-work-status") != record["status"]
            ):
                failures.append(
                    f'{record["status"]} row changed its canonical label')
            elif status.locator(".work-row-status-dot").count() != 1:
                failures.append(
                    f'{record["status"]} row lacks its state dot')
            if record["status_label"] not in row.inner_text():
                failures.append(
                    f'{record["status"]} status is absent from button name')
        if row.get_by_text(record["age"], exact=True).count() != 1:
            failures.append(f'{record["status"]} row lost its age')
        if row.locator("strong").evaluate(
                "node => node.scrollWidth > node.clientWidth"):
            failures.append(f'{record["status"]} title is clipped')
        if viewport == "mobile":
            copy_box = row.locator(":scope > span").nth(0).bounding_box()
            meta_box = row.locator(".work-row-meta").bounding_box()
            if (not copy_box or not meta_box
                    or meta_box["y"] <= copy_box["y"]):
                failures.append(
                    f'{record["status"]} compact metadata is not below copy')
    return {"failures": failures, "passed": not failures}


def run(out: Path) -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is required: pip install playwright && "
              "playwright install chromium", file=sys.stderr)
        return 2

    config = FixtureConfig()
    server = FixtureServer(
        ("127.0.0.1", 0), Handler, config, FixtureRuntime(config))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    # The quota-recovery scenario is a different immutable config, so it
    # runs on its own server instead of mutating the shared one.
    quota_config = FixtureConfig(quota_recovery_decision=True)
    quota_server = FixtureServer(
        ("127.0.0.1", 0), Handler, quota_config, FixtureRuntime(quota_config))
    threading.Thread(target=quota_server.serve_forever, daemon=True).start()
    quota_base = f"http://127.0.0.1:{quota_server.server_address[1]}"
    observations = []
    edge_contracts = {"passed": False}
    long_content_overflow = {"passed": False}
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            for label, width, height in VIEWPORTS:
                server.runtime = FixtureRuntime(config)
                context = browser.new_context(viewport={"width": width, "height": height})
                page = context.new_page()
                page.goto(base + "/work-preview", wait_until="networkidle")
                page.wait_for_timeout(700)
                home = _layout_observation(page, label)
                if page.get_by_role(
                        "button", name="Load older Work", exact=True,
                ).count() != 1:
                    home["failures"].append(
                        "Work pagination does not use the shared Load older label")
                page.screenshot(
                    path=str(out / f"home-{label}-{width}x{height}.png"),
                    full_page=False,
                )
                composer = _home_composer_observation(
                    page,
                    out / f"home-composer-{label}-{width}x{height}.png",
                )
                interaction = _exercise_live_contract(
                    page, label,
                    out / f"note-{label}-{width}x{height}.png",
                    out / f"canvas-{label}-{width}x{height}.png",
                    server)
                note = interaction.pop("note_layout")
                canvas = interaction.pop("canvas_layout")
                passed = not home["failures"] and not note["failures"] \
                    and not canvas["failures"] \
                    and composer["passed"] and interaction["passed"]
                observations.append({
                    "viewport": label,
                    "size": [width, height],
                    "home": home,
                    "home_composer": composer,
                    "note": note,
                    "canvas": canvas,
                    "interaction": interaction,
                    "passed": passed,
                })
                server.runtime = FixtureRuntime(config)
                page.goto(
                    base + "/work-preview#/builds",
                    wait_until="networkidle",
                )
                page.wait_for_timeout(700)
                builds = _layout_observation(page, label)
                if page.get_by_role(
                        "button", name="Load older Builds", exact=True,
                ).count() != 1:
                    builds["failures"].append(
                        "Build pagination does not use the shared Load older label")
                page.screenshot(
                    path=str(out / f"builds-{label}-{width}x{height}.png"),
                    full_page=False,
                )
                build_rows = page.locator("[data-build-id]")
                if build_rows.count() != 1:
                    builds["failures"].append(
                        f"expected one proof Build, found {build_rows.count()}")
                    build_detail = {"layout": {}, "failures": ["detail not opened"]}
                else:
                    build_rows.click()
                    page.get_by_role(
                        "heading", name="Ship the Work product", exact=True,
                    ).wait_for()
                    page.wait_for_timeout(700)
                    build_detail = _layout_observation(page, label)
                    approval_specification = (
                        _approval_specification_observation(page))
                    build_detail["approval_specification"] = approval_specification
                    build_detail["failures"].extend(
                        approval_specification["failures"])
                    intent_trace = _intent_trace_observation(page)
                    build_detail["intent_trace"] = intent_trace
                    build_detail["failures"].extend(intent_trace["failures"])
                    page.screenshot(
                        path=str(
                            out / f"build-detail-overview-{label}-"
                            f"{width}x{height}.png"),
                        full_page=False,
                    )
                    page.locator(".intent-trace").scroll_into_view_if_needed()
                    page.screenshot(
                        path=str(
                            out / f"build-intent-trace-{label}-"
                            f"{width}x{height}.png"),
                        full_page=False,
                    )
                    proof_spine = _proof_spine_observation(
                        page, server.runtime.build_detail())
                    build_detail["proof_spine"] = proof_spine
                    build_detail["failures"].extend(proof_spine["failures"])
                    page.screenshot(
                        path=str(
                            out / f"build-detail-{label}-{width}x{height}.png"),
                        full_page=False,
                    )
                observations[-1]["builds"] = builds
                observations[-1]["build_detail"] = build_detail
                quota_server.runtime = FixtureRuntime(quota_config)
                page.goto(
                    quota_base + "/work-preview?proof=quota#/builds/M-WORK-1",
                    wait_until="networkidle",
                )
                page.get_by_role(
                    "heading", name="Ship the Work product", exact=True,
                ).wait_for()
                quota_failures = []
                for text_value in (
                    "Reviewed change can be merged",
                    "Make one merge attempt now?",
                    "Merge once",
                    "Keep open",
                    "Runs one merge attempt against the exact reviewed head.",
                    "Keeps this Build paused. No GitHub action runs automatically.",
                ):
                    if page.get_by_text(text_value, exact=True).count() != 1:
                        quota_failures.append(
                            f"quota recovery control missing: {text_value}")
                page.screenshot(
                    path=str(
                        out / f"build-quota-recovery-{label}-{width}x{height}.png"),
                    full_page=False,
                )
                page.locator('[data-decision-choice="defer"]').click()
                page.get_by_text("Ready to review", exact=True).wait_for()
                quota_request = next((
                    request for request in reversed(quota_server.runtime.requests)
                    if request.get("operation") == "answer_decision"
                ), {})
                if quota_request.get("choice") != "defer":
                    quota_failures.append(
                        "Keep open did not record the defer choice")
                if page.get_by_role(
                        "button", name="Review decision", exact=True).count():
                    quota_failures.append(
                        "answered quota decision remained actionable")
                quota_recovery = {
                    "choice": quota_request.get("choice"),
                    "resulting_state": "Ready to review",
                    "failures": quota_failures,
                    "passed": not quota_failures,
                }
                observations[-1]["quota_recovery"] = quota_recovery
                observations[-1]["passed"] = (
                    observations[-1]["passed"] and quota_recovery["passed"])
                server.runtime = FixtureRuntime(config)
                proof_variants = {}
                for variant_id, title, required_copy in (
                    (
                        "M-WORK-PARTIAL",
                        PARTIAL_FAILED_BUILD["title"],
                        ("Failed", "Not applicable", "Unresolved work:",
                         "Residual risk:", "Missing evidence:"),
                    ),
                    (
                        "M-WORK-MISSING",
                        MISSING_EVIDENCE_BUILD["title"],
                        ("Not recorded yet", "Missing evidence:"),
                    ),
                    (
                        "M-WORK-READY",
                        READY_RESULT_BUILD["title"],
                        ("Ready to review", "Open delivered change"),
                    ),
                    (
                        "M-WORK-INCOMPLETE",
                        INCOMPLETE_SPEC_BUILD["title"],
                        ("Exact specification unavailable", "Not recorded"),
                    ),
                ):
                    page.goto(
                        base + f"/work-preview#/builds/{variant_id}",
                        wait_until="networkidle",
                    )
                    page.get_by_role(
                        "heading", name=title, exact=True,
                    ).wait_for()
                    variant = _layout_observation(page, label)
                    page.screenshot(
                        path=str(
                            out / f"build-{variant_id.lower()}-overview-"
                            f"{label}-{width}x{height}.png"),
                        full_page=False,
                    )
                    record = {
                        "M-WORK-PARTIAL": PARTIAL_FAILED_BUILD,
                        "M-WORK-MISSING": MISSING_EVIDENCE_BUILD,
                        "M-WORK-READY": READY_RESULT_BUILD,
                        "M-WORK-INCOMPLETE": INCOMPLETE_SPEC_BUILD,
                    }[variant_id]
                    proof = _proof_spine_observation(page, record)
                    variant["proof_spine"] = proof
                    variant["failures"].extend(proof["failures"])
                    visible = page.locator("#work-main").inner_text()
                    for copy in required_copy:
                        if copy not in visible:
                            variant["failures"].append(
                                f"{variant_id} missing visible truth: {copy}")
                    if "undefined" in visible:
                        variant["failures"].append(
                            f"{variant_id} rendered undefined")
                    if variant_id == "M-WORK-READY":
                        result_action = page.locator(
                            "p.build-result-action a",
                            has_text="Open delivered change",
                        )
                        if result_action.count() != 1:
                            variant["failures"].append(
                                "ready Build missing its one primary result action")
                        else:
                            if result_action.get_attribute("href") != (
                                    READY_RESULT_BUILD["result_action"]["url"]):
                                variant["failures"].append(
                                    "ready Build result action URL changed")
                            if result_action.get_attribute("target") != "_blank":
                                variant["failures"].append(
                                    "ready Build result action does not open separately")
                            rel = set(
                                (result_action.get_attribute("rel") or "").split())
                            if not {"noopener", "noreferrer"}.issubset(rel):
                                variant["failures"].append(
                                    "ready Build result action lacks link isolation")
                    if variant_id == "M-WORK-INCOMPLETE":
                        if "Network access\nNot recorded" not in visible:
                            variant["failures"].append(
                                "incomplete network rendered as a permission")
                        if "Expected duration\nNot recorded · watchdog only" not in visible:
                            variant["failures"].append(
                                "incomplete duration was not rendered as an observation")
                        if "limits.timeout_seconds" in visible or "Timeout" in visible:
                            variant["failures"].append(
                                "legacy timeout vocabulary leaked into consumer copy")
                        if "network access, expected duration" not in visible.lower():
                            variant["failures"].append(
                                "incomplete fields lack human-readable problem labels")
                        if page.locator(
                                '[data-decision-choice="approve"]:disabled',
                        ).count() != 1:
                            variant["failures"].append(
                                "incomplete specification approval is enabled")
                        if page.locator(
                                '[role="alert"]',
                                has_text="Exact specification unavailable",
                        ).count() != 1:
                            variant["failures"].append(
                                "incomplete specification alert is duplicated")
                    else:
                        disclosure = page.locator(
                            ".proof-disclosure").first
                        if disclosure.count() and disclosure.evaluate(
                                "node => node.open"):
                            variant["failures"].append(
                                "complete specification disclosure is open")
                    page.screenshot(
                        path=str(
                            out / f"build-{variant_id.lower()}-{label}-"
                            f"{width}x{height}.png"),
                        full_page=False,
                    )
                    proof_variants[variant_id] = variant
                observations[-1]["proof_variants"] = proof_variants
                observations[-1]["passed"] = (
                    observations[-1]["passed"]
                    and not builds["failures"]
                    and not build_detail["failures"]
                    and all(
                        not variant["failures"]
                        for variant in proof_variants.values()
                    )
                )
                page.goto(
                    base + "/work-preview#/library/knowledge",
                    wait_until="networkidle",
                )
                page.get_by_role(
                    "heading", name="Library", exact=True,
                ).wait_for()
                page.wait_for_timeout(700)
                library = _layout_observation(page, label)
                if page.locator(".knowledge-card").count() != len(KNOWLEDGE):
                    library["failures"].append(
                        f"expected {len(KNOWLEDGE)} Knowledge record")
                if page.locator(".visual-card").count() != len(VISUALS):
                    library["failures"].append(
                        f"expected {len(VISUALS)} accepted Visual")
                visuals_collapsed = page.locator(
                    ".visual-card:not([open])").count() == len(VISUALS)
                visual_summary_height = page.locator(
                    ".visual-card").first.evaluate(
                    "node => node.getBoundingClientRect().height")
                library["visuals_collapsed"] = visuals_collapsed
                library["visual_summary_height"] = visual_summary_height
                if not visuals_collapsed or visual_summary_height > 220:
                    library["failures"].append(
                        "accepted Visuals are not scan-first summary rows")
                if page.get_by_role(
                        "heading", name="Visuals", exact=True).count() != 1:
                    library["failures"].append(
                        "populated Visuals category is not visible")
                if page.get_by_role(
                        "heading", name="Knowledge", exact=True).count() != 1:
                    library["failures"].append(
                        "populated Knowledge category is not visible")
                if page.locator(".visual-empty").count():
                    library["failures"].append(
                        "category empty state is visible beside useful content")
                if page.get_by_text("Use in Work", exact=True).count():
                    library["failures"].append("unsupported Use in Work action")
                if page.get_by_text("Original record", exact=True).count() != len(KNOWLEDGE):
                    library["failures"].append(
                        "full Knowledge source record is not progressively disclosed")
                page.screenshot(
                    path=str(out / f"library-{label}-{width}x{height}.png"),
                    full_page=False,
                )
                visual = page.locator(".visual-card").first
                visual.locator(":scope > .visual-summary").click()
                if page.locator(
                        ".visual-card[open] .visual-proof:visible").count() != 1:
                    library["failures"].append(
                        "accepted Visual detail does not reveal proof")
                source_work = visual.get_by_role(
                    "link", name=WORK_SUMMARY["title"], exact=True)
                source_build = visual.get_by_role(
                    "link", name=BUILD_SUMMARY["title"], exact=True)
                if source_work.count() != 1 or source_work.get_attribute(
                        "href") != "#/work/idea-I-WORK-1":
                    library["failures"].append(
                        "accepted Visual does not link to its source Work")
                if source_build.count() != 1 or source_build.get_attribute(
                        "href") != "#/builds/M-WORK-1":
                    library["failures"].append(
                        "accepted Visual does not link to its source Build")
                page.screenshot(
                    path=str(
                        out / f"library-visual-detail-{label}-{width}x{height}.png"),
                    full_page=False,
                )
                if source_work.count() == 1:
                    source_work.focus()
                    page.keyboard.press("Enter")
                    page.wait_for_url("**#/work/idea-I-WORK-1")
                    page.get_by_role(
                        "heading", name=WORK_SUMMARY["title"],
                        exact=True).wait_for()
                    page.goto(
                        base + "/work-preview#/library/knowledge",
                        wait_until="networkidle",
                    )
                    visual = page.locator(".visual-card").first
                    visual.locator(":scope > .visual-summary").click()
                visual.locator(":scope > .visual-summary").click()
                knowledge = page.locator(".knowledge-card").first
                provenance = knowledge.locator(
                    "details.knowledge-provenance").last
                provenance.locator("summary").click()
                source_knowledge_build = provenance.get_by_role(
                    "link", name="View source Build", exact=True)
                if (source_knowledge_build.count() != 1
                        or source_knowledge_build.get_attribute(
                            "href") != "#/builds/M-WORK-1"):
                    library["failures"].append(
                        "Knowledge provenance does not link to its source Build")
                page.screenshot(
                    path=str(out / (
                        f"library-knowledge-provenance-{label}-{width}x{height}.png")),
                    full_page=False,
                )
                if source_knowledge_build.count() == 1:
                    source_knowledge_build.focus()
                    page.keyboard.press("Enter")
                    page.wait_for_url("**#/builds/M-WORK-1")
                    page.get_by_role(
                        "heading", name=BUILD_SUMMARY["title"],
                        exact=True).wait_for()
                    page.goto(
                        base + "/work-preview#/library/knowledge",
                        wait_until="networkidle",
                    )
                older_button = page.get_by_role(
                    "button", name="Load older Knowledge", exact=True)
                if older_button.count() != 1:
                    library["failures"].append(
                        "truncated Library does not offer older Knowledge")
                else:
                    older_button.click()
                    page.locator(".knowledge-card").nth(len(KNOWLEDGE)).wait_for()
                    if page.locator(".knowledge-card").count() != (
                            len(KNOWLEDGE) + len(OLDER_KNOWLEDGE)):
                        library["failures"].append(
                            "older Knowledge did not join the Library")
                    if page.get_by_role(
                            "button", name="Load older Knowledge", exact=True).count():
                        library["failures"].append(
                            "completed Library still offers the same older page")
                page.screenshot(
                    path=str(
                        out / f"library-expanded-{label}-{width}x{height}.png"),
                    full_page=False,
                )
                page.goto(
                    base + "/work-preview?harness-state=library-more-error#/library/knowledge",
                    wait_until="networkidle",
                )
                page.get_by_role(
                    "heading", name="Library", exact=True,
                ).wait_for()
                page.get_by_role(
                    "button", name="Load older Knowledge", exact=True,
                ).click()
                page.get_by_text(
                    "Older Knowledge could not be loaded.", exact=True,
                ).wait_for()
                library_more_error_recovers = (
                    page.locator(".knowledge-card").count() == len(KNOWLEDGE)
                    and page.get_by_role(
                        "button",
                        name="Try loading older Knowledge again",
                        exact=True,
                    ).count() == 1
                )
                if not library_more_error_recovers:
                    library["failures"].append(
                        "older Knowledge failure did not preserve content and retry")
                library["older_failure_recovery"] = library_more_error_recovers
                observations[-1]["library"] = library
                observations[-1]["passed"] = (
                    observations[-1]["passed"] and not library["failures"])
                states = _state_matrix(page, base, label)
                observations[-1]["state_matrix"] = states
                observations[-1]["passed"] = (
                    observations[-1]["passed"]
                    and states["passed"]
                )
                work_statuses = _work_status_observation(page, base, label)
                page.screenshot(
                    path=str(
                        out / f"home-statuses-{label}-{width}x{height}.png"),
                    full_page=True,
                )
                observations[-1]["work_statuses"] = work_statuses
                observations[-1]["passed"] = (
                    observations[-1]["passed"]
                    and work_statuses["passed"]
                )
                context.close()
            overflow_context = browser.new_context(
                viewport={"width": 390, "height": 844})
            overflow_page = overflow_context.new_page()
            long_content_overflow = _long_content_overflow_observation(
                overflow_page, base)
            overflow_context.close()
            edge_context = browser.new_context(
                viewport={"width": 390, "height": 844})
            edge_page = edge_context.new_page()
            edge_contracts = _exercise_edge_contracts(edge_page, base, server)
            edge_context.close()
            compact_context = browser.new_context(
                viewport={"width": 320, "height": 844})
            compact_page = compact_context.new_page()
            work_statuses_compact = _work_status_observation(
                compact_page, base, "mobile")
            compact_page.screenshot(
                path=str(out / "home-statuses-compact-320x844.png"),
                full_page=True,
            )
            compact_context.close()
            browser.close()
    finally:
        server.shutdown()
        quota_server.shutdown()

    result = {
        "production_assets": str(WEB_ROOT),
        "observations": observations,
        "edge_contracts": edge_contracts,
        "long_content_overflow": long_content_overflow,
        "work_statuses_compact": work_statuses_compact,
        "passed": (
            bool(observations)
            and all(row["passed"] for row in observations)
            and edge_contracts["passed"]
            and long_content_overflow["passed"]
            and work_statuses_compact["passed"]
        ),
    }
    (out / "observations.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"Work proof: {'PASS' if result['passed'] else 'FAIL'} · {out}")
    return 0 if result["passed"] else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out")
    parser.add_argument(
        "--serve-only", action="store_true",
        help="serve the inline API and production assets until interrupted")
    parser.add_argument(
        "--without-policy", action="store_true",
        help="with --serve-only, omit the policy route to prove native recovery")
    parser.add_argument(
        "--without-missions", action="store_true",
        help="with --serve-only, omit missions to prove native recovery")
    parser.add_argument(
        "--without-decisions", action="store_true",
        help="with --serve-only, omit decisions to prove native recovery")
    parser.add_argument(
        "--empty-decisions", action="store_true",
        help="with --serve-only, return no current decisions")
    parser.add_argument(
        "--decision-answer-result",
        choices=("success", "failure", "failure-once"),
        default="success",
        help="with --serve-only, force the native decision-answer outcome")
    parser.add_argument(
        "--quota-recovery-decision", action="store_true",
        help=("with --serve-only, expose the paused GitHub watchdog decision "
              "instead of the approval fixture"))
    parser.add_argument(
        "--without-jobs", action="store_true",
        help="with --serve-only, omit planning jobs to prove native recovery")
    parser.add_argument(
        "--failed-job", action="store_true",
        help="with --serve-only, return one retryable failed planning job")
    parser.add_argument(
        "--job-retry-fails", action="store_true",
        help="with --serve-only, make the failed planning-job retry fail")
    parser.add_argument(
        "--backlog", choices=("available", "empty", "unavailable"),
        default="available",
        help="with --serve-only, choose the native Backlog state")
    parser.add_argument(
        "--retire-result", choices=("success", "failure", "failure-once"),
        default="success",
        help="with --serve-only, force the native Backlog retirement outcome")
    parser.add_argument(
        "--repositories",
        choices=("available", "empty", "unavailable"),
        default="available",
        help="with --serve-only, choose the native repository-list state")
    parser.add_argument(
        "--repository-root", default="/repos/ANOTHER-REPOSITORY",
        help="with --serve-only, expose this repository root to native clients")
    parser.add_argument(
        "--empty-work", action="store_true",
        help="with --serve-only, return an empty native Work collection")
    parser.add_argument(
        "--work-create-result",
        choices=(
            "success", "failure", "failure-once", "unauthorized",
            "offline", "scripted",
        ),
        default="success",
        help="with --serve-only, force the native Work-create outcome")
    parser.add_argument(
        "--empty-builds", action="store_true",
        help="with --serve-only, return an empty native Builds collection")
    parser.add_argument(
        "--all-build-states", action="store_true",
        help="with --serve-only, return representative native Builds in all six states")
    parser.add_argument(
        "--canvas-save-result",
        choices=("success", "conflict", "read-only", "offline"),
        default="success",
        help="with --serve-only, force one native Canvas save outcome")
    args = parser.parse_args(argv)
    try:
        config = FixtureConfig.from_args(args)
    except ValueError as error:
        parser.error(str(error))
    if args.serve_only:
        server = FixtureServer(
            ("127.0.0.1", 8767), Handler, config, FixtureRuntime(config))
        print("Work proof server: http://localhost:8767/work-preview", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0
    return run(_output_dir(args.out))


if __name__ == "__main__":
    raise SystemExit(main())
