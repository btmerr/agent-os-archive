"""Maintenance reminders, projected by architecture_contract; dates do not gate releases."""

SUNSETS = (
    (
        "containment-hazard-ship-deny-list",
        "agentos/verification_preflight.py",
        "CANDIDATE_MUTATING_MODULES",
        "2026-10-01",
        "the parity-proof cron green track record per AGENTS.md",
        "Deny-list for test modules known to mutate the candidate repo "
        "during verification; shrink as each module earns a green track "
        "record on the parity-proof cron.",
    ),
    (
        "fast-path-legacy-event-skipped-encoding-reader",
        "agentos/build_product.py",
        "and event.get(\"kind\") == \"workflow.fast_path\"",
        "2026-11-01",
        "Idea 01KZ50FH9EJKXKZ68T9W3C23K5",
        "The one shared fast-path skip-truth reader, _fast_path_skip_"
        "metadata, falls back to the legacy workflow.fast_path event "
        "encoding only for pre-unification graph rows that predate the "
        "canonical Evidence.skipped dict; retire the fallback when the "
        "epoch cut leaves no pre-unification rows.",
    ),
    (
        "timeout-seconds-rename",
        "agentos/mission.py",
        "timeout_seconds",
        "2026-09-08",
        "Idea 01KZA1WVMCCW0AK302ZS60MRCE",
        "expected-duration semantics under a legacy name; rename rides "
        "the mechanical-change class.",
    ),
    (
        "interim-remote-tier-seatbelt-ssh",
        "corpus/notes/2026-08-08-remote-host-tier-decision.md",
        "STATUS: interim",
        "2026-10-15",
        "the microVM/container-class lane (decision Memory "
        "01KZH9A11W3HKZPTBNS802HYGF; substrate script "
        "tools/setup-jamburgr-linux-vm.sh)",
        "Owner decision 2026-08-08: the jamburgr remote-execution lane "
        "accepts Seatbelt-over-SSH as an interim isolation tier. Landing "
        "the guest-kernel-boundary lane flips the note to STATUS: "
        "superseded, which removes this entry in the same change.",
    ),
    (
        "fix-run-replay-row",
        "agentos/transitions.py",
        "fix_run replay row",
        "2026-11-01",
        "the epoch-3 cut",
        "14 measured Epoch-2 Events (VERIFYING/REVIEWING -> RUNNING) depend "
        "on the `fix_run` rows for replay; retired auto-fix writes no new "
        "ones. Drop the rows once the epoch-3 cut leaves no Events behind "
        "them.",
    ),
    (
        "fix-exhausted-replay-row",
        "agentos/transitions.py",
        "fix_exhausted replay row",
        "2026-11-01",
        "the epoch-3 cut",
        "6 measured Epoch-2 Events (VERIFYING/REVIEWING/WAITING/FAILED -> "
        "RECOVERY_REQUIRED) depend on the `fix_exhausted` rows for replay; "
        "retired auto-fix writes no new ones. Drop the rows once the "
        "epoch-3 cut leaves no Events behind them.",
    ),
    (
        "merged-as-cancelled-replay-row",
        "agentos/transitions.py",
        "merged-as-cancelled replay row",
        "2026-11-01",
        "the epoch-3 cut",
        "3 measured Epoch-2 Events depend on the (DRAFT_READY, CANCELLED) "
        "row's `merge_finalized` trigger for replay, from the pre-"
        "migration service writer. Drop it once the writer fully migrates "
        "to the (WAITING, MERGED) terminal and the epoch-3 cut leaves no "
        "Events behind it.",
    ),
    (
        "worktree-allocation-historical-status-reader",
        "agentos/runner/worktrees.py",
        "historical_status",
        "2026-11-01",
        "the epoch-3 cut",
        "WorktreeAllocation is identity-only; lifecycle is derived "
        "evidence-first from durable worktree.cleaned graph Events. "
        "historical_status reads the legacy `status` field solely for "
        "pre-migration payloads. Drop it once the epoch-3 cut leaves no "
        "pre-migration allocation payload with a stored status field.",
    ),
)


EPOCH_SUNSETS = (
    (
        "m1-m2-routing-compatibility-reader",
        "agentos/mission.py",
        "mission_routing_view",
        2,
        "the Epoch-3 graph epoch cut",
        "mission_routing_view is the non-mutating read adapter for "
        "historical M1 (bare routing snapshot) and M2 "
        "(model/execution_effort/mission_class/routing_rationale, no "
        "routing_decision) Mission payloads. PR642 WP 5.9 flipped the "
        "Oracle planner onto writing one authoritative routing_decision "
        "per Mission; new Missions no longer need this reader. Drop the "
        "adapter and this entry once the epoch-3 cut leaves no "
        "pre-routing_decision Mission for it to read.",
    ),
)
