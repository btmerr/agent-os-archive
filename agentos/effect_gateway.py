"""The typed inventory of consequential provider operations (roadmap E06, first slice).

E06 extends the access broker (agentos/access_broker.py: exact arguments,
target and destination bound to one approval, expiry, revocation checked
before dispatch, an intent journaled before the provider call, and an
ambiguous outcome reconciled by observation instead of a repeat) to each
consequential operation, one operation at a time. This module is the list
those operations are onboarded from. Every provider mutation in the code
must appear here, with whether it runs through the broker and, if not yet,
what binds it today. tests/test_effect_gateway.py scans the code, so a new
mutation cannot be added without a typed entry.
"""

from __future__ import annotations

from dataclasses import dataclass

BROKERED, BOUND, MECHANICAL = "brokered", "bound", "mechanical"


@dataclass(frozen=True)
class Operation:
    id: str
    provider: str
    call_site: str
    gateway: str
    binds: str
    approval: str
    reconciliation: str


OPERATIONS = (
    Operation("acp.session.tool_call", "acp", "agentos/agent_protocol.py:request_permission",
              BROKERED, "run, runtime, session, request id, interrupt id and digest, and the chosen allow_once option",
              "the approving tool interrupt answer through a one-use AccessGrant expiring with the interrupt; "
              "revocation checked before dispatch",
              "broker and interrupt intents recorded before sending; ambiguous sends stay unresolved and are never resent"),
    Operation("codex.app_server.approval", "codex", "agentos/codex_app_server.py:request_approval",
              BOUND, "the exact app-server approval method and parameters and their interrupt digest",
              "a person answers the held tool interrupt with the matching digest; accept once, never acceptForSession",
              "reply intent recorded before sending; ambiguous sends are never retried automatically"),
    Operation("claude.permission.can_use_tool", "claude", "agentos/runner/claude.py:request_permission",
              BOUND, "the run, session, control request id and exact tool name and input, and their interrupt digest; "
              "a reused request id with changed input is refused",
              "a person answers the original held tool interrupt with the matching digest; one allow for this exact "
              "call, never updatedPermissions or any session-wide rule, and never through an edited successor",
              "reply intent recorded before sending; an ambiguous send stays in doubt and is never replayed, "
              "including by a reconstructed bridge"),
    Operation("github.draft_pull_request.create_or_recover", "github", "agentos/runner/deliver.py:create_or_recover",
              BROKERED, "repository, run, head branch, reviewed candidate digest, destination",
              "the mission approval answer through an AccessGrant (one use, expiry, revocation)",
              "intent journaled first; an existing draft for the same head is recovered, never duplicated"),
    Operation("git.push.delivery_branch", "github", "agentos/runner/deliver.py:create_or_recover",
              BROKERED, "the exact reviewed head pushed to the run's own branch",
              "inside the draft pull request grant above",
              "the remote branch head is observed before a retry"),
    Operation("github.pull_request.ready", "github", "agentos/service.py:_gh_ready",
              BOUND, "the delivered pull request number and repository",
              "the merge grant that authorizes the merge it precedes",
              "idempotent: a ready pull request stays ready"),
    Operation("github.pull_request.merge", "github", "agentos/runner/deliver.py:merge_exact_head",
              BROKERED, "pull request number, exact head SHA, repository, base branch and the merge-grant digest",
              "the sha256 digest of the active owner merge grant (agentos/merge_grant.py) covering the "
              "repository, through an AccessGrant (one use, expiry, revocation)",
              "intent journaled before gh merge; exact merged head settles success, open permits retry, API failure stays unresolved"),
    Operation("git.push.gated_main", "github", "agentos/runner/deliver.py:push_gated_main",
              BROKERED, "commit, expected base, repository, refs/heads/main and the green gate verdict digest",
              "the active repository-covering merge-grant digest through a single-use AccessGrant; revocation checked before push",
              "intent journaled before push; remote main at commit settles success, expected base permits a fresh grant, any other head stays unresolved"),
    Operation("git.push.merge_train", "github", "agentos/runner/merge_train.py:push",
              BOUND, "the green train's exact top commit and --force-with-lease on the expected base",
              "the merge grant and a green gate verdict bound to the train's top commit and tree",
              "lease refusal when main moved; every pull request head is rechecked before the push"),
    Operation("git.push.auto_revert", "github", "agentos/main_auto_revert.py:_push",
              BOUND, "the revert commit, written on main's fetched tip, and a lease on that tip",
              "the active repository-covering merge grant (github.automerge), a failure confirmed again at the tip, "
              "and a green focused gate on the revert with the failing modules added",
              "lease refusal when main moved; one attempt per first bad commit, recorded before any retry"),
    Operation("git.push.delivery_head", "github", "agentos/runner/deliver.py:push_delivery_head",
              BROKERED, "repository, run, head branch, exact verified head and active merge-grant digest",
              "the digest of the active merge grant covering the repository, through a one-use AccessGrant",
              "intent journaled before push; remote ref at expected head settles success, prior head permits retry, anything else stays unresolved"),
    Operation("git.push.mechanical_descendant", "github", "agentos/runner/deliver.py:push_mechanical_descendant",
              MECHANICAL, "an atomic push of a verified descendant onto the expected base",
              "the mission approval and the redelivery evidence",
              "atomic push: both refs move or neither does"),
    Operation("git.push.restore_mechanical_head", "github", "agentos/runner/deliver.py:restore_mechanical_head",
              MECHANICAL, "an atomic restore of the prior head when the base changed",
              "the mission approval",
              "atomic push: both refs move or neither does"),
    Operation("github.pull_request.close_superseded", "github", "agentos/runner/deliver.py:close_superseded_pull_request",
              MECHANICAL, "a superseded pull request named by the successor's supersession",
              "the recorded supersession reference",
              "a marker comment makes the close retry-idempotent"),
    Operation("git.push.remote_transfer", "remote host", "agentos/runner/remote.py:transfer_branch",
              MECHANICAL, "a validated branch name and object id to the worker's own clone",
              "the run placement", "a repeat push of the same object is a no-op"),
)


def by_call_site() -> dict[str, list[Operation]]:
    sites: dict[str, list[Operation]] = {}
    for operation in OPERATIONS:
        sites.setdefault(operation.call_site, []).append(operation)
    return sites


def coverage() -> dict:
    """How many operations each gateway carries; the broker's share grows as they onboard."""
    counts = {BROKERED: 0, BOUND: 0, MECHANICAL: 0}
    for operation in OPERATIONS:
        counts[operation.gateway] += 1
    return {"operations": len(OPERATIONS), **counts,
            "not_yet_brokered": [op.id for op in OPERATIONS if op.gateway != BROKERED]}
