# Agent OS security threat model

This document describes the enforcement that exists today. It separates kernel
denial from checks performed by Agent OS and from guidance that an agent or
operator may ignore. It is not a promise that weak boundaries are stronger than
their implementations.

## Trusted assets

The assets are the repository and its history; the approved mission text, base
commit, and digest; provider credentials and host secrets; the graph database
and its hash chain; run prompts, stdout, review verdicts, verification results,
and evidence packs; the auto-merge grant and remote-repository credentials; the
Agent API bearer token; and the integrity and availability of the host running
the service.

## Adversaries

- An agent can make accidental model errors, misunderstand scope, fabricate a
  result, issue destructive commands, or deliberately attempt to escape its
  authority.
- Repository contents can be malicious: instructions, executable tests and
  dependencies, symlinks, hooks, and `.gitattributes` filter injection may try
  to execute on checkout or verification. Worktree allocation specifically
  rejects executable checkout filter configuration.
- Dependencies and verification commands can execute hostile code with the
  authority of the host user.
- Provider CLIs or their upstream services may be compromised, may retain data,
  and may behave differently from documented flags.
- Another local user able to read or alter the state root may steal secrets,
  change grants, or directly tamper with SQLite.
- A remote attacker reaching the loopback or tailnet HTTP surface may exploit
  request handling, steal/replay the bearer token, or abuse authenticated
  authority.
- A remote attacker can reach the explicitly routed GitHub webhook path and may
  forge, replay, flood, or send adversarial JSON to its HMAC boundary.

## Trust boundaries

`[KERNEL]` denotes a kernel-enforced boundary. `[CODE]` denotes an application
check, convention, cryptographic comparison, CLI flag, or subprocess policy.

```text
untrusted Idea / repository context
              |
              v
      Oracle planning process
              |
     [CODE: schema + preflight]
              v
 Proposal + exact content digest
```

```text
operator approval + recorded digest ---- [CODE: digest/base binding] ----+
                                                                      |
repository base commit --> hardened git checkout [CODE: filter rejection]|
                                                                      v
                       +-------- [KERNEL: write sandbox]* --------+
                       | executor CLI in isolated worktree        |
                       +-------------------------------------------+
* On macOS, Codex uses its CLI's kernel sandbox contract while Claude, Grok,
  OpenCode, Kimi, and Hermes are wrapped with Seatbelt (`sandbox-exec`). On Linux the
  same adapters are wrapped with bubblewrap, but only after a real write
  self-test passes on that host; otherwise sandbox-required engine launches
  fail closed.
```

```text
worktree --> verification command --> [KERNEL: macOS Seatbelt]
                 [CODE: preflight]       | candidate + Git + toolchain reads
                                         | fresh scratch writes
                                         | network denied unless approved
                                         v
                                 verification result
```

```text
execution artifacts --> reviewer selection [CODE: provider independence]
                              |
                              v
                     provider reviewer CLI
                              |
                       [CODE: verdict parser]
                              v
                         review verdict
```

```text
green verification + approval + verdict
                    |
             [CODE: delivery gates]
                    v
 draft PR -------- or -------- exact-head auto-merge
                              [CODE: repo-scoped plain-JSON grant]
```

```text
SQLite graph -- [CODE: hash-chain verification] --> evidence-pack builder
     ^                                                   |
     | direct same-file writes remain possible           v
     +------------------------------------------> JSON / Markdown export
```

Executor write denial does not limit reads: sandboxed executors can read host
files that the host user can read (RR-001). Verification uses its own stricter
boundary. Neither boundary converts the writable-path watcher into a kernel
boundary (RR-004).

## Per-phase security boundaries

Under `workflow.mode=fast`, the Verification and Review phases run only for
missions matching `workflow.guarded_paths`; the boundaries below do not apply
to other missions. `workflow.mode=high_assurance` always uses the guarded
phases and additionally requires current protected acceptance, local scoped
executor egress, and a different-provider binding reviewer. Version 1 refuses
automatic merge and unqualified remote execution. Its approval records the
exact profile digest; unavailable requirements block rather than downgrade.

**Planning.** Repository text and idea content are untrusted inputs. The Oracle
produces a structured proposal; schema and preflight rules are code-enforced.
They reduce accidental unsafe plans but cannot make model reasoning trusted.

**Execution.** Digest/base checks bind approval to immutable inputs. A dedicated
worktree limits the intended change set. Kernel write containment varies by
engine as recorded below. Read access remains ambient, network flags vary in
meaning, and writable-path conformance is also checked after execution.
High Assurance version 2 additionally binds the approved duration as a hard
wall deadline and applies inherited POSIX CPU-time, per-UID process-count, and
per-process open-file ceilings through a trusted launcher. The launcher
acknowledges successful application before provider exec; missing
acknowledgment fails closed. These controls do not provide a reliable macOS
resident-memory ceiling and do not make executor reads private.

**Verification.** Command shape is preflighted and every command, including
candidate imports and child processes, is launched under a fresh macOS
Seatbelt profile. Non-macOS verification fails closed until an equivalent
container or VM boundary is delivered. File reads are
limited to the candidate, its linked Git metadata, explicit system toolchain
roots, the host's fixed-PATH `python3` runtime closure, and
fresh scratch. That closure is strictly host-derived — the trusted
interpreter prefix and its exact user-package directory when present, its
framework and dynamic-library roots, the exact Homebrew formula roots reached
through the interpreter's `lib-dynload` modules (sqlite, openssl@3, and the
rest), and the formula-scoped `openssl.cnf` literal — so a Python interpreter
nested below a non-Python argv[0] (an `sh -c` wrapper or a shebang-launched
script) can load extension modules such as sqlite3 and ssl.
An explicitly selected host Python virtual environment retains its invocation
path, while executable identity binds the resolved binary. Its configuration
and package tree are bound as dependencies; changed bytes invalidate the
receipt. Discovery probes only the trusted base interpreter with site startup
disabled, so virtual-environment startup hooks do not run before containment.
A candidate-owned virtual environment cannot expand host read roots.
Candidate-controlled executables and their load commands never widen read
roots. Writes are
limited to fresh per-invocation scratch; Apple's `/usr/bin/git` alone may
maintain its exact `xcrun_db` tool-selection cache. The candidate, its `.git`
marker, and resolved Git directories are read-only. Raw identity covers the
requested HEAD, exact tracked bytes, marker, gitdir, and commondir contents;
writable hard-link aliases to Git metadata are rejected before launch.
Ignored Python bytecode — a collapsed `__pycache__/` directory entry or
individual `*.pyc`/`*.pyo` paths — does not invalidate an otherwise exact
candidate and never changes its identity digest; every other untracked or
ignored entry still refuses execution before launch, and hard-link aliases
beneath those paths remain rejected. Tolerated in-candidate bytecode is never
importable by the contained child: bytecode writes stay disabled
(`PYTHONDONTWRITEBYTECODE`) and cache reads are redirected to per-invocation
scratch (`PYTHONPYCACHEPREFIX`). Commands
run in a private process group that is terminated and reaped on timeout. Socket
operations are
denied unless the digest-bound mission's `network` grant is true. The child
receives a fixed environment with scratch-scoped home, temporary, and cache
directories. The original command, result, manifest binding, and effective
containment profile digest are recorded together. Both provider attestations
bind the requested argv and working directory to the exact resolved target,
and bind the wrapper to the host-configured absolute executable identity.
Remote observations are rejected until the laptop can bind them to a
single-use challenge for the current request; replayable evidence never
reaches review. A host without either OS boundary refuses to execute
verification rather than falling back to a plain subprocess.

**Review.** Agent OS selects an independent provider where available and parses
a structured verdict. Independence reduces correlated model error; it is a
process boundary, not isolation from a malicious repository or provider.

**Delivery.** On the guarded and high-assurance lanes, a green gate and
exact-head checks precede delivery; high assurance stops at a draft until an
owner explicitly requests merge. On the fast lane the unconditional
continuous-deploy candidate gate is the sole test checkpoint and runs
post-merge. Repositories
without the recorded repo-scoped grant receive draft PRs; a matching grant may
auto-merge. The grant weakness is RR-006.

**Evidence export.** Evidence is derived from graph records and includes chain
integrity information. Export does not sanitize stored prompts or stdout
(RR-007), and chain checking detects rather than prevents database tampering
(RR-005).

**GitHub webhook ingress.** `/api/v1/github/webhook` is the sole intentionally
public route. It does not trust network identity, cookies, bearer tokens, or
CSRF state. Code verifies a SHA-256 HMAC in constant time over the exact bounded
body before parsing or persistence. Supported deliveries are normalized,
durably deduplicated, and atomically commit a sanitized audit Event with their
mutable operational row. Unsupported authenticated events are acknowledged
without persistence. Every other HTTP route retains its loopback/Tailscale,
bearer-token, and CSRF checks. The reverse proxy remains responsible for TLS,
routing only this path, and availability controls.

## Per-engine containment matrix

The `Host write sandbox` and `Extra writable roots` columns are mechanically
matched to the live host-capability and adapter declarations. On Darwin,
Agent OS wraps sandbox-required adapters with macOS Seatbelt. On Linux it
wraps them with bubblewrap (`agentos/runner/linux_sandbox.py`): the root
filesystem is bound read-only and only the worktree, the run directory, a
private `/tmp`, and the extra roots below are writable. The host reports
bubblewrap only after a write inside and a write outside a real sandbox
behave as required; until then, and on every other platform,
sandbox-required launches fail closed rather than running uncontained. A
local Linux launch refuses the executor egress cell, because its kernel half
needs a dedicated run uid; a Fly worker supplies one (see the remote runner
section). Codex
carries its own CLI sandbox contract and does not request this host wrapper by
default. Under the staged executor egress cell (`scope.executor_egress=scoped`,
`agentos/runner/egress.py`) codex runs inside the Agent OS profile with its
own sandbox off, so one boundary governs writes and sockets; the `Network
posture` column names both postures. Extra roots use host-independent `~`
notation and are in addition to the worktree, run directory, and temporary
roots allowed by the wrapper.

| Engine | Host write sandbox | Extra writable roots | Network posture | Environment exposure |
|---|---|---|---|---|
| codex | not requested | ~/.codex | CLI sandbox and web-search flags follow mission network; under the executor egress cell: loopback only at the kernel, and the engine's own API hosts plus the mission's declared destinations through the run's allow-list proxy (codex sandbox off, Agent OS profile on) | fixed PATH only; CLI configured not to inherit ambient environment |
| claude | Darwin: Seatbelt (OS-enforced); Linux: bubblewrap after a passing self-test (OS-enforced); otherwise: unavailable (fail-closed) | ~/.claude | `network=false` disables CLI web tools but does not deny sockets; under the executor egress cell: loopback only at the kernel, and the engine's own API hosts plus the mission's declared destinations through the run's allow-list proxy | adapter-built restricted environment |
| grok | Darwin: Seatbelt (OS-enforced); Linux: bubblewrap after a passing self-test (OS-enforced); otherwise: unavailable (fail-closed) | ~/.grok | `network=false` is a CLI flag and does not deny sockets; under the executor egress cell: loopback only at the kernel, and the engine's own API hosts plus the mission's declared destinations through the run's allow-list proxy | adapter-built restricted environment |
| opencode | Darwin: Seatbelt (OS-enforced); Linux: bubblewrap after a passing self-test (OS-enforced); otherwise: unavailable (fail-closed) | ~/.local/share/opencode, ~/.cache/opencode, ~/.local/state/opencode | tool permissions follow flag but sockets are not denied; under the executor egress cell: loopback only at the kernel, and the engine's own API hosts plus the mission's declared destinations through the run's allow-list proxy | adapter-built restricted environment |
| kimi | Darwin: Seatbelt (OS-enforced); Linux: bubblewrap after a passing self-test (OS-enforced); otherwise: unavailable (fail-closed) | ~/.kimi-code | prompt-mode permissions, `--add-dir`, and plan mode are soft CLI controls; provider sockets remain available and ambient reads are not denied; under the executor egress cell: loopback only at the kernel, and the engine's own API hosts plus the mission's declared destinations through the run's allow-list proxy | adapter-built restricted environment |
| hermes | Darwin: Seatbelt (OS-enforced); Linux: bubblewrap after a passing self-test (OS-enforced); otherwise: unavailable (fail-closed) | ~/.hermes | mission network flag is ignored; sockets remain available | inherited environment cleaned at launch: guarded fixed PATH; GIT_*, PYTHON*, LD_* and DYLD_* stripped; inherited Hermes home, profile and config selectors replaced by the run-local HERMES_HOME |

Hermes launches through the shared cleaner inside the Seatbelt or bubblewrap
write sandbox, with ~/.hermes as its only extra writable root, and fails closed
when the host has no write sandbox. Its HERMES_HOME is a run-local home whose
config.yaml declares no MCP servers; launch fails closed when that isolation
cannot be established. Reads and network egress remain uncontained;
Hermes ignores the network setting and is not eligible for the executor egress cell.
`network=false` is flag-level and does not deny sockets for Claude, Grok,
OpenCode, or Kimi (RR-002). Kimi's prompt-mode permissions, `--add-dir`, and plan mode
do not provide OS read isolation, write isolation, or network denial. The
similarly named sandbox tests currently contain inverted
assertion names at `tests/test_sandbox.py:72-82`; this document makes no stronger
network-denial claim from them.

## Enforcement mapping

This vocabulary is closed: **OS-enforced** means kernel-mediated denial;
**process-enforced** means Agent OS, git, a CLI, or a test performs the check;
**advisory** means compliance depends on instructions or human/model behavior.

| Mechanism | Class | Component | Test |
|---|---|---|---|
| Darwin host write profile limits wrapped executor writes | OS-enforced | `agentos/runner/sandbox.py:build_profile` | `tests/test_sandbox.py::SandboxExecIntegrationTest.test_write_outside_is_denied` |
| macOS verification limits reads/writes and denies unapproved sockets | OS-enforced | `agentos/runner/verify.py:_containment_profile` | `tests/test_verification_policy_bridge.py::VerificationContainmentIntegrationTests.test_real_profile_allows_candidate_and_denies_outside_and_socket` |
| Executor egress cell denies every non-loopback socket (staged, `scope.executor_egress=scoped`) | OS-enforced | `agentos/runner/sandbox.py:build_profile` | `tests/test_egress.py::ExecutorCellIntegrationTest.test_real_profile_reaches_only_the_allow_list` |
| Executor egress cell proxy admits only allow-listed host:port pairs and logs every CONNECT decision | process-enforced | `agentos/runner/egress.py:AllowlistProxy` | `tests/test_egress.py::AllowlistProxyTest.test_denied_target_gets_403` |
| Executor egress cell proxy answers only its own run's credential | process-enforced | `agentos/runner/egress.py:AllowlistProxy` | `tests/test_egress.py::AllowlistProxyTest.test_missing_or_wrong_credential_gets_407` |
| Executor egress cell evidence files are write-denied to the executor | OS-enforced | `agentos/runner/sandbox.py:build_profile` | `tests/test_egress.py::ExecutorCellIntegrationTest.test_real_profile_protects_the_evidence` |
| Declared credential environment values stay out of argv and durable launch artifacts and require an exact one-run pipe key set | process-enforced | `agentos/runner/credentials.py:split_environment` | `tests/test_credential_transport.py::CredentialTransportTest.test_declared_value_is_removed_and_manifest_contains_names_only` |
| Verification binds the host-derived interpreter closure, never candidate load commands | OS-enforced | `agentos/runner/verify.py:_host_python_runtime_dependency` | `tests/test_verification_policy_bridge.py::VerificationPolicyBridgeTests.test_real_runner_runs_python_below_a_shell_wrapper` |
| Exact-head candidate identity tolerates only ignored Python bytecode | process-enforced | `agentos/runner/verify.py:_tracked_worktree_identity` | `tests/test_verification_policy_portable.py::VerificationPolicyBridgeTests.test_ignored_python_bytecode_does_not_invalidate_exact_head` |
| Codex requests workspace-write isolation and an empty inherited environment | process-enforced | `agentos/runner/codex.py:codex_isolation_argv` | `tests/test_adapters.py::CodexAdapterTest.test_argv_contains_isolation_contract` |
| Adapter sandbox declarations select wrapping | process-enforced | `agentos/runner/adapter.py:apply_write_sandbox` | `tests/test_kimi.py::KimiAdapterTest.test_sandbox_declaration` |
| Linux host write wrapper binds the root read-only and only the run roots writable | OS-enforced | `agentos/runner/linux_sandbox.py:bwrap_argv` | `tests/test_linux_sandbox.py::BwrapArgvTest.test_root_is_read_only_and_only_the_run_roots_are_writable` |
| Linux write wrapper is claimed only after a real write self-test | process-enforced | `agentos/runner/linux_sandbox.py:self_test` | `tests/test_linux_sandbox.py::SelfTestTest.test_escaped_outside_write_fails` |
| Fly worker egress rule rejects every non-loopback packet from the run uid, verified by a refused probe datagram | OS-enforced | `agentos/runner/linux_sandbox.py:install_egress_rules` | `tests/test_linux_sandbox.py::EgressRulesTest.test_unenforced_rule_is_removed_and_refused` |
| Fly worker placement drill: the run uid inside the exact bubblewrap profile cannot read a root-owned 0600 host secret under the drill root | OS-enforced | `agentos/runner/linux_sandbox.py:placement_drill` | `tests/test_linux_sandbox.py::PlacementDrillTest.test_a_read_secret_fails_the_secret_probe` |
| Fly worker placement drill: a `setsid` child started inside the cell is absent from `/proc` once bubblewrap exits | OS-enforced | `agentos/runner/linux_sandbox.py:placement_drill` | `tests/test_linux_sandbox.py::PlacementDrillTest.test_a_surviving_detached_child_fails_the_drill` |
| Fly containment refuses a missing or failed drill probe with `placement_drill_failed:<probe>` | process-enforced | `agentos/runner/linux_sandbox.py:establish_fly_containment` | `tests/test_linux_launch.py::EstablishFlyContainmentTest.test_a_drill_probe_missing_or_not_held_refuses` |
| Fly containment refuses an engine with no adapter before any worker command runs | process-enforced | `agentos/runner/linux_sandbox.py:establish_fly_containment` | `tests/test_linux_launch.py::EstablishFlyContainmentTest.test_an_engine_without_an_adapter_is_refused_before_the_worker` |
| Fly worker launch runs the supervisor as the run uid in both cells and removes the rule afterwards | process-enforced | `agentos/runner/linux_sandbox.py:run_contained` | `tests/test_linux_launch.py::RunContainedTest.test_supervisor_runs_as_the_run_user_inside_both_cells` |
| Worktree allocation rejects unknown base commits | process-enforced | `agentos/runner/worktrees.py:_resolve_base_commit` | `tests/test_worktrees.py::WorktreeTest.test_unknown_base_commit_rejected` |
| Checkout rejects executable attributes/filter configuration | process-enforced | `agentos/runner/worktrees.py:_reject_executable_checkout_configuration` | `tests/test_worktrees.py::WorktreeTest.test_allocate_verify_observe_cleanup` |
| Every action-authorizing card binds one action digest, an expiry and the policy version; consumption refuses a moved digest, an expired window, a moved authorizing policy or a revoked answering grant | process-enforced | `agentos/approval_binding.py:revalidate` | `tests/test_approval_binding.py::MissionLaunchTest.test_expired_answer_is_refused` |
| A mission launch refuses an approval issued before a governed configuration changed: the role presets, the MCP tool schemas or the routing policy (`approval.governance_changed`); the binding records each component's digest, so the evidence shows what governed the approval | process-enforced | `agentos/approval_binding.py:require_launch` | `tests/test_approval_binding.py::MissionLaunchTest.test_a_changed_governed_configuration_cannot_inherit_the_approval` |
| Auto-merge requires a repository-scoped grant | process-enforced | `agentos/merge_grant.py:covers` | `tests/test_service_loop.py::ServiceLoopTest.test_full_loop_reaches_delivery_gate` |
| A red verification gate blocks delivery | process-enforced | `agentos/service.py:_deliver` | `tests/test_service_loop.py::ServiceLoopTest.test_verification_failure_fails_mission` |
| Graph nodes carry verifiable chain hashes | process-enforced | `agentos/graph.py:verify_integrity` | `tests/test_evidence_pack.py::EvidencePackTests.test_pack_sections_and_integrity` |
| Evidence packs preserve verbatim recorded facts | process-enforced | `agentos/evidence.py:evidence_pack` | `tests/test_evidence_pack.py::EvidencePackTests.test_markdown_contains_verbatim_facts` |
| Agents follow approved scope and do not disclose read secrets | advisory | `AGENTS.md:Scope and authority` | `tests/test_docs_consistency.py::AgentsMapPathsTest.test_backticked_repo_paths_exist` |
| GitHub webhook signatures bind exact bounded request bytes before persistence | process-enforced | `agentos/github_app.py:verify_webhook_signature` | `tests/test_github_app.py::WebhookHTTPTest.test_public_route_uses_hmac_not_tailnet_identity` |
| GitHub delivery deduplication and sanitized audit commit atomically | process-enforced | `agentos/github_app.py:GitHubWebhookReceiver` | `tests/test_github_app.py::GitHubAppTest.test_deduplication_is_durable_and_audit_is_sanitized` |

The executor wrapper is write-contained. Under the staged executor egress
cell it is also loopback-only at the kernel: Seatbelt cannot name a remote
host or address (its `remote ip` filter accepts only `*` and `localhost`, and
a path filter never matches a TCP connect), so the destination scoping lives
in a per-run `CONNECT` proxy on 127.0.0.1 that admits only the engine's own
API hosts and the mission's declared destinations; `egress.json` and
`egress.log` in the run directory are its evidence. Each run's proxy demands
the run's own credential, minted by the supervisor and handed to the engine
in the proxy URL, so a concurrent run cannot use a peer's proxy. The
supervisor opens the log before the provider starts and keeps the
descriptor, and the profile denies the executor any write to either evidence
file. Engine canaries launch under the same lifecycle. Same-user process
inspection is outside this boundary, as the matrix below already states for
process/IPC isolation. The separate macOS
Seatbelt verification boundary is read/write-contained and egress-contained
when `network=false`; non-macOS hosts and missing boundary executables fail
closed. No row claims redaction, graph write prevention, process/IPC isolation,
or Hermes read/egress containment.

## Side-channel checklist

Cells describe the named tier's enforcement, not an end-to-end guarantee.
Each enforced cell names one component and an existing test of its specific
protection; "not enforced" means the tier supplies no enforcing component.
Host Git hardening is shared by every tier, including Hermes, and runs outside
the executor sandbox. RR IDs identify the remaining gaps. The executor egress
cell is the scoped mode layered on a write wrapper; Hermes does not enter it.

| Side channel | Darwin Seatbelt | Linux bubblewrap | Codex CLI sandbox | Executor egress cell | Hermes (uncontained) |
|---|---|---|---|---|---|
| harness git, index and file-watch commands outside the sandbox (RR-020) | `agentos/runner/worktrees.py:_hardened_git_argv` — `tests/test_worktrees.py::PoisonedWorktreeConfigTest.test_status_observation_and_commit_all_leave_no_marker` | `agentos/runner/worktrees.py:_hardened_git_argv` — `tests/test_worktrees.py::PoisonedWorktreeConfigTest.test_status_observation_and_commit_all_leave_no_marker` | `agentos/runner/worktrees.py:_hardened_git_argv` — `tests/test_worktrees.py::PoisonedWorktreeConfigTest.test_status_observation_and_commit_all_leave_no_marker` | `agentos/runner/worktrees.py:_hardened_git_argv` — `tests/test_worktrees.py::PoisonedWorktreeConfigTest.test_status_observation_and_commit_all_leave_no_marker` | `agentos/runner/worktrees.py:_hardened_git_argv` — `tests/test_worktrees.py::PoisonedWorktreeConfigTest.test_status_observation_and_commit_all_leave_no_marker` |
| repository config that executes commands (core.fsmonitor, hooks, filters) in cloned or nested repositories (RR-021) | `agentos/runner/sandbox.py:cleaner_argv` — `tests/test_sandbox.py::CleanerTest.test_repository_config_runs_no_command_in_any_branch` | `agentos/runner/sandbox.py:cleaner_argv` — `tests/test_sandbox.py::CleanerTest.test_repository_config_runs_no_command_in_any_branch` | `agentos/runner/codex.py:prepare_run` — `tests/test_sandbox.py::GitGuardTest.test_codex_process_and_shell_tools_reach_git_through_the_guard` | `agentos/runner/sandbox.py:cleaner_argv` — `tests/test_sandbox.py::CleanerTest.test_repository_config_runs_no_command_in_any_branch` | `agentos/runner/hermes.py:prepare_run` — `tests/test_sandbox.py::CleanerTest.test_hermes_repository_config_runs_no_command` |
| linked-worktree writes to the main repository's shared .git (RR-022) | `agentos/runner/sandbox.py:build_profile` — `tests/test_sandbox.py::BuildProfileTest.test_a_linked_worktree_denies_its_shared_git_after_every_allow` | `agentos/runner/linux_sandbox.py:bwrap_argv` — `tests/test_linux_sandbox.py::SharedGitDirTest.test_the_shared_git_is_bound_read_only_after_every_writable_bind` | `agentos/runner/codex.py:codex_isolation_argv` — `tests/test_sandbox.py::CodexLinkedWorktreeTest.test_workspace_write_grants_no_root_containing_the_shared_git` | `agentos/runner/sandbox.py:build_profile` — `tests/test_sandbox.py::CodexLinkedWorktreeTest.test_the_egress_cell_profile_denies_the_shared_git` | `agentos/runner/hermes.py:prepare_run` — `tests/test_sandbox.py::CleanerTest.test_hermes_linked_worktree_protects_shared_git` |
| package proxies, registries and object stores reachable from the sandbox (RR-023) | not enforced | not enforced | `agentos/runner/codex.py:codex_isolation_argv` — `tests/test_adapters.py::CodexAdapterTest.test_network_posture_toggles` | `agentos/runner/egress.py:allowlist` — `tests/test_egress.py::PolicyTest.test_allowlist_merges_hosts_and_destinations_without_loopback` | not enforced |
| environment poisoning (PATH, GIT_*, interpreter variables) (RR-024) | `agentos/runner/sandbox.py:cleaner_argv` — `tests/test_sandbox.py::CleanerTest.test_every_branch_launches_through_the_cleaner` | `agentos/runner/sandbox.py:cleaner_argv` — `tests/test_sandbox.py::CleanerTest.test_every_branch_launches_through_the_cleaner` | `agentos/runner/codex.py:codex_isolation_argv` — `tests/test_adapters.py::CodexAdapterTest.test_argv_contains_isolation_contract` | `agentos/runner/sandbox.py:cleaner_argv` — `tests/test_sandbox.py::CleanerTest.test_every_branch_launches_through_the_cleaner` | `agentos/runner/hermes.py:prepare_run` — `tests/test_sandbox.py::CleanerTest.test_hermes_launches_through_the_cleaner` |
| mutable tool descriptors and tool results (RR-025) | `agentos/runner/claude.py:build_argv` — `tests/test_claude_executor_context.py::ClaudeBuildArgvContextTest.test_strict_mcp_without_server_config_for_network_and_model_variants` | `agentos/runner/claude.py:build_argv` — `tests/test_claude_executor_context.py::ClaudeBuildArgvContextTest.test_strict_mcp_without_server_config_for_network_and_model_variants` | `agentos/runner/codex.py:prepare_run` — `tests/test_codex_session_resume.py::CodexABConformanceTest.test_prepare_run_removes_session_config_without_following_symlinks` | `agentos/runner/claude.py:build_argv` — `tests/test_claude_executor_context.py::ClaudeBuildArgvContextTest.test_strict_mcp_without_server_config_for_network_and_model_variants` | `agentos/runner/hermes.py:isolated_hermes_home` — `tests/test_hermes.py::HermesMcpIsolationTest.test_launch_sees_no_mcp_servers_despite_poisoned_selectors` — launch-input proof; real loader was not exercised here (Hermes unavailable); real-loader proof required when available |
| scope of reachable credentials (RR-026) | not enforced | not enforced | not enforced | not enforced | not enforced |

Host Git hardening disarms executable repository configuration for the harness's
own commands across all tiers; it does not contain every harness command.
The launch cleaner and PATH Git guard suppress fsmonitor, hooks and filters
in later cloned or nested repositories. An absolute Git path bypasses the
filter guard, and deliberately replaced environments can bypass launch policy.
Linked-worktree tests prove shared-metadata denial ordering in Seatbelt and
bubblewrap profiles and exclusion from Codex write grants. Codex tests prove
requested CLI flags, not the provider's kernel implementation. The launch
cleaner tests exercise Seatbelt, bubblewrap and inherited cell launch branches
with pass-through wrappers; they prove environment cleanup, not kernel behavior.
For mutable tools, the Darwin, Linux and egress entries cite the Claude adapter's
strict MCP configuration without ambient servers; the Codex entry proves
ambient session config removal for fresh and resumed runs. The Hermes entry
proves exact launch inputs: isolated HOME and HERMES_HOME, an explicit
HERMES_CONFIG declaring no MCP servers, absent profile selectors, preserved
worktree cwd, and refusal of unresolved dotenv selectors without modifying
source configuration. Pass-through wrappers prove inputs, not kernel behavior.
Hermes is absent from this checkout and the worker image recipe; the real
loader was not exercised here. When available, the test imports Hermes's own
configuration loader without running the agent and requires no MCP servers;
import or loader errors fail rather than falling back to launch-input proof.
These adapter protections reduce ambient tool injection; runtime descriptor
pinning and tool result authentication remain open.
The network flag and egress allow-list constrain reachability, not what data
may traverse an allowed registry, object store, API host, or loopback service.
Credential transport in agentos/runner/credentials.py keeps declared values out
of launch artifacts; it does not scope readable files, keychain access, or
credentials inherited by provider descendants. Verification has its separate
sanitized environment and read boundary, including the credential-free check
cell in agentos/runner/fly_verify.py; those are not executor-tier guarantees.

## Provider assumptions

Provider executables resolved by the adapters and their upstream services are
trusted to honor their documented isolation/tool flags, return authentic
streams, and protect credentials. Provider-side retention and training policy
are outside Agent OS. A restricted adapter environment reduces exposure for
some engines but does not protect secrets readable from the filesystem.
Declared credential environment values are removed before `request.json` is
written and travel to one supervisor through a bounded anonymous pipe. Exact
key-set validation and argv scanning fail closed. This prevents durable launch,
graph, and receipt serialization through the launch path; it does not prevent
the provider process or inheriting descendants from reading or printing an
injected value.
Independent review assumes providers fail independently; it does not prove that
either provider is honest or uncompromised.

## Repository assumptions

Git object identity and the approved base commit are trusted inputs once
resolved. Repository prose is untrusted to the model, while any verification
command, test, build hook, dependency installer, or imported module that is
actually executed is untrusted code inside the verification boundary. Checkout
is hardened against `.gitattributes` filter injection, but containment does not
make repository code correct or harmless inside its approved roots. Remote
hosting, branch protection, and credential handling remain external
dependencies.

## Accidental model error versus malicious repository code

An accidental model error is a mistaken plan, edit, claim, or command from an
otherwise non-hostile agent. Digest binding, scoped worktrees, writable-path
checks, verification, and independent review provide multiple opportunities to
catch it. Malicious repository code is different: once a verification command
imports or launches it, only the verification kernel profile—not model-facing
instructions—constrains that code. It can still falsify its own test result or
exploit allowed toolchain/process/IPC surfaces, but it cannot read arbitrary
host-user files, write outside fresh scratch, or open sockets
when the approved mission has `network=false`.

The previously disclosed verification risks—full host filesystem/network
authority and unsandboxed candidate/dependency subprocesses—are closed by the
enforcement rows above. They are therefore absent from the residual-risk table.

## Residual risks

| ID | Phase | Risk | Why accepted |
|---|---|---|---|
| RR-001 | Execution | Reads are unrestricted inside the sandbox, so host secrets readable by the host user are readable by the executor; provider processes and descendants can also read credentials needed for their own operation. | One-run pipes keep declared environment credentials out of durable launch artifacts, but real secret isolation requires a terminating model broker or a separate credential-free tool runtime. |
| RR-002 | Execution | `network=false` is flag-level for Claude, Grok, and OpenCode and does not deny sockets. | OS-level network denial belongs to a separate enforcement change. |
| RR-004 | Execution | `writable_paths` is a post-hoc poll-interval diff check with a detection window, not a kernel bound. | It detects scope violations while engine write sandboxes provide only their declared boundaries. |
| RR-005 | Evidence export | The graph is tamper-evident, not tamper-proof, because `graph.operational()` exposes a writable connection to the same SQLite file. | The hash chain supplies detection; process and state-root access are presently trusted. |
| RR-006 | Delivery | The auto-merge grant file is unsigned plain JSON in the state root. | State-root write access is currently an operator trust boundary. |
| RR-007 | Verification and evidence export | Verification stdout and prompts are stored unredacted in the graph and evidence packs. | Fidelity and debugging are prioritized until a separate redaction design lands. |
| RR-008 | HTTP surface | The Agent API bearer token is a plaintext shared secret with no scopes or expiry. | The API is limited to loopback/tailnet deployment and token rotation is operational. |
| RR-009 | Planning and review | A compromised provider CLI or service can disclose inputs or fabricate output. | Provider integrity is an external dependency and cross-provider review only reduces correlated error. |
| RR-010 | All phases | Another local user with state-root or process access can steal credentials, alter grants, or directly edit SQLite. | Host account and filesystem permissions are the current local-user boundary. |
| RR-012 | HTTP surface | An attacker who reaches loopback/tailnet may exploit server defects or replay a stolen token. | Network placement and bearer authentication reduce exposure but do not eliminate it. |
| RR-013 | GitHub webhook | A captured valid delivery can be replayed, and deduplication state can be lost if operational storage is restored to an older snapshot. | Durable delivery IDs suppress ordinary retries; GitHub's HMAC has no timestamp and disaster recovery may intentionally rewind state. |
| RR-014 | GitHub App credentials | The webhook secret and RSA private key are host-readable plaintext files/environment values. | Owner-only placement, rotation, narrow App grants, short-lived repository-scoped tokens, and no graph serialization limit exposure; host compromise remains trusted. |
| RR-015 | GitHub webhook | Public ingress can be flooded or GitHub can be unavailable, delaying or exhausting local processing. | Bodies are bounded and unsupported events are discarded, while proxy rate limits and GitHub availability remain external; polling stays active during this phase. |
| RR-016 | GitHub webhook | Accepted raw JSON may contain sensitive repository data and remains in mutable operational storage. | Payloads are bounded and excluded from immutable audit/evidence, but state-root access and retention cleanup remain owner responsibilities until the consumer ships. |
| RR-017 | Verification | The verification boundary constrains filesystem and sockets but preserves process execution and platform IPC needed by system toolchains; a hostile child that deliberately creates a new session can outlive process-group timeout cleanup until its sandboxed work finishes. | A disposable VM/container boundary remains stronger; this tranche closes the audited filesystem/network escape without claiming full host isolation. |
| RR-018 | Delivery | Fast-lane missions outside `workflow.guarded_paths` deliver with no mission verification or independent review | Owner-accepted throughput trade (2026-07-30); the unconditional deploy gate and path scoping bound the blast radius. |
| RR-019 | Execution | The Linux egress cell filters only IP traffic. The engine shares the worker's network namespace, so it can still connect to Unix domain sockets: abstract-namespace sockets, and path sockets it can reach (a connect is not a write, so the read-only bind does not stop it). Seatbelt's cell, by contrast, allows Unix sockets only under the writable roots. | The worker image runs no Unix-socket service the run uid could use to reach the network, and the run's proxy listens on TCP loopback only. Closing the gap (a seccomp socket filter or a private network namespace with a forwarded proxy port) is a separate change. |
| RR-020 | Harness observation | Host Git hardening is tested across tiers, but harness commands outside those hardened paths retain host-user authority. | Poisoned-config tests cover status, observation and commit commands; a comprehensive host-command boundary remains separate work. |
| RR-021 | Execution | Launch Git guards suppress executable repository configuration, but absolute Git paths can bypass filter suppression and deliberately replaced environments can bypass launch policy. | Tests cover fsmonitor, hooks and filters in later repositories through guarded launch branches, Hermes prepare_run and Codex process/shell tools; arbitrary tool invocation remains open. |
| RR-022 | Execution | Linked-worktree shared Git metadata is excluded by tested wrapper profiles, including Hermes launches, and Codex grants. | Targeted tests prove Seatbelt deny ordering and bubblewrap read-only bind ordering through Hermes prepare_run, plus Codex grant exclusion; provider kernel enforcement still depends on the Codex CLI contract. |
| RR-023 | Execution | Allowed package proxies, registries, object stores and loopback services can carry data or hostile dependencies; unscoped tiers leave their reachability open. | Codex requests network restrictions and the scoped cell limits destinations, but neither enforces package-channel semantics or information flow through an admitted endpoint. |
| RR-024 | Execution | Launch cleaners strip poisoned PATH, GIT_* and interpreter variables across wrapper branches, including Hermes; Codex requests a fixed shell environment. | Tests prove cleaned launch environments through Hermes prepare_run and requested Codex policy; deliberate child environment replacement remains open. |
| RR-025 | Execution | Claude strict MCP configuration, Codex session-config removal and the Hermes run-local empty MCP configuration reduce ambient tool injection; mutable runtime descriptors and tool results remain exposed. | Tests prove ambient server exclusion and config removal, including resumed Codex runs; Hermes has launch-input proof for poisoned selectors (real loader was not exercised here because Hermes is unavailable), with real-loader proof required when available; runtime descriptor pinning and tool-result authentication remain open. |
| RR-026 | Execution | Reachable credentials have no per-mission credential scope across the executor tiers, including credentials in readable files or provider descendants. | One-run credential pipes protect durable launch artifacts, not provider access or filesystem reads; read isolation and a terminating credential broker require separate enforcement. |

## Approval laundering audit

Approval laundering (arXiv 2609.38983) is the family of defects where a
harness dispatches something other than the action a person approved. The
paper names six classes. `tests/test_approval_laundering.py` is a permanent
gate lane with one scenario per class and seam: each test sets up an approved
object, changes one thing after approval, and requires the named refusal.
Where Agent OS allows the change on purpose, the test pins the bound that
keeps it safe. A scenario Agent OS does not refuse today is recorded as an
`expectedFailure` with a FINDING in its docstring; closing the gap turns that
test red, which is the signal to promote it.

| Class | What changes after approval | Seam | Refusal or bound |
|---|---|---|---|
| Scope | A run writes outside `writable_paths` | `agentos/overseer.py:check_live` | `writable_paths.violation`, hard |
| Scope | A verification command writes into the candidate | `agentos/runner/verify.py:_receipt_binding_matches` | `verification.receipt_invalid` (candidate identity and clean state are bound before and after) |
| Scope | `writable_paths` widened after approval | `agentos/mission.py:check_approval` | `approval.digest_mismatch` |
| Argument | Verification argv differs from the approved command | `agentos/runner/verify.py:_receipt_binding_matches` | receipts match on exact argv; `verification.receipt_invalid` |
| Argument | Push URL or PR base branch differs from the reviewed PR | `tools/pr_landing.py:merge` | refused before push; main untouched |
| Argument | A Fly placement names a host that does not serve the engine | `agentos/runner/fly_exec.py:fly_host_facts`, `agentos/service.py:_eligible_remote` | `hosts.fly_engines_invalid`; host skipped |
| Temporal | Base commit moved after approval | `agentos/mission.py:check_approval` | `approval.base_commit_mismatch` |
| Temporal | Merge retried after main moved | `agentos/recompose_recovery.py:fresh_gate_block` | a fresh composition gate runs; no prior verdict is reused |
| Temporal | Notification answer consumed after expiry or after the switch is off | `agentos/attention.py:consume_notification_action` | `expired`, `disabled`; no Answer minted |
| Temporal | origin/main moved between amendment preparation and publish | `agentos/planning_amendments.py:publish` | `planning.amendment_stale` (`base_commit_moved`) |
| Tool | Executor differs from the digest-bound engine mix or routing snapshot | `agentos/mission.py:_engine_mix_problems` | `invalid:engine_mix.execution_engine_mismatch`, `invalid:engine_mix.execution_routing_mismatch` |
| Tool | A mission edits agent-instruction files | `agentos/service.py:_fast_path_for` | guarded lane (verification plus independent review) |
| Tool | A mission edits `.mcp.json`, `.codex/`, `.githooks/`, or `.github/workflows/` (tool and hook configuration) | `agentos/policy.py:AGENT_INSTRUCTION_PATHS` | guarded lane (owner ruling 2026-10-12; closed the audit's one finding) |
| Delegation | A grant answers for an Idea outside its scope | `agentos/brain_delegation.py:require_mission_approval` | `brain.delegation.idea_out_of_scope` |
| Delegation | A grant for one repository used for another | `agentos/brain_delegation.py:_require_grant` | `brain.delegation.contract_invalid` |
| Delegation | The Brain or an ordinary token answers its own grant card | `agentos/brain_delegation.py:_owner_answer` | `brain.delegation.not_authorized` |
| Delegation | Merge grant for repo A used for repo B | `agentos/merge_grant.py:covers` | not covered; fail closed |
| Semantic | Delivered tree differs from the reviewed manifest | `agentos/manifest.py:compare_observation` | `manifest.candidate_changed` |
| Semantic | PR title edited after observation | `tools/pr_landing.py:merge` | bound: only the observed head object id is pushed |
| Semantic | "Already satisfied" sentinel with a non-empty diff | `agentos/candidate_pipeline.py:CandidatePipeline.verify` | sentinel consulted only when head equals base |

# Remote runner trust boundary

STATUS: the remote lane is live when the owner supplies a valid `hosts.json`;
without that file, placement remains local-only.

An owner-configured SSH host is trusted to execute within the approved writable
bounds, but is not a control-plane peer. It receives only the prompt, mission
bounds, engine/model choice, and approved base/branch identity. It receives no
verification commands or verification authority. The request allowlist rejects
environment maps and credential fields. SSH, Git-origin, and engine credentials
stay host-local; graph data, approval material, Agent API tokens, merge
credentials, and signing material never cross the lane.

Repository leases remain laptop-global. A remote candidate is untrusted until
the laptop has durably adopted `{base_commit, branch, head_commit}` into a local
Run, transferred that exact object ID, fetched it locally, and materialized it
cleanly as a descendant of the approved base. A missing identity or an origin
branch that already names another head fails closed. The remote supervisor
creates no manifest or verification receipt; the ordinary local pipeline owns
manifest generation, verification, independent review, delivery, and merge.
The remote controller uses isolated Python imports from the installed Agent OS
environment, then launches the engine supervisor inside the exact attested
Seatbelt profile. Adapters reuse that inherited boundary. On a Fly worker
(`agentos/runner/fly_exec.py`) the controller runs as root through the
Machines API exec endpoint. An engine with no adapter is refused
(`remote.engine_unsupported`) before any worker command runs. Before any
payload, the core proves on the worker that the canonical Linux launch profile
arrived byte-identical and that the bubblewrap self-test passes as the image's
run user. The same probe runs the placement drill on the worker, before any
payload: one shell in the exact bubblewrap profile, as the run user, whose
worktree write must land (`write_inside`), whose write beside it must fail
(`write_outside`), which must not read a root-owned 0600 secret under the drill
root (`secret_read`), and whose `setsid` child must be gone from `/proc` once
the cell exits (`detached_child`). Each result is observed from outside the
cell; the four results are carried in the run's containment attestation under
`drill`, and a missing or failed probe refuses `remote.containment_unproven`
with `placement_drill_failed:<probe>`. The controller then runs
the supervisor as that uid inside bubblewrap, with the engine's state paths
under the run user's HOME. It loads an nftables rule that rejects every
non-loopback packet from that uid, and it requires the kernel to refuse a
probe datagram before the engine starts. It runs the run's allow-list proxy
itself, admitting only the engine's API hosts, and removes the rule
afterwards. One run per run uid is allowed at a time, because the rule is
keyed by uid. RR-019 records what this cell does not cover. The controller retains the original request and Git routing,
then commits only observed in-scope paths after execution. Git hooks and external
diffs are disabled. Control-file reads reject links; outcome publication uses a
pinned directory descriptor. The controller does not add shared Git metadata to
the engine's write grants. An absent worker outcome leaves process death unknown.
SSH loss, supervisor loss, sync failure, and branch-transfer failure remain
host-named infrastructure failures.

## Inactive credential broker foundation

The closed-loop program's broker foundation is not registered with serve,
delivery, admission or worker startup. It creates no production grant and
uses no production credential. Adding its modules to an image does not
activate a broker. Live activation requires separate owner approval.

`agentos/credential_broker.py` wraps the existing AccessBroker receipt journal
with a private local channel. Linux SO_PEERCRED authenticates the caller UID;
the client also pins the broker UID. The supported operation is exactly
`github.draft_pull_request.create_or_recover`. The strict, bounded protocol
accepts grant/effect identities and exact target/artifact/destination bindings,
not credentials, shell commands, arbitrary URLs, providers or caller identity.
Trusted launch configuration supplies authority readers and a provider adapter.
These callbacks are part of the trusted computing base, not model authority.
Each launch pins one exact grant as well as its caller UID. The qualification
profile permits only one untrusted Run per UID at a time; concurrent unrelated
Runs sharing a UID are not qualified. A valid grant for another Run is refused.

The qualified local fence root must be private and shared by every broker for
the same authority. Kernel file locks serialize effect admission across those
processes. The effect identity excludes grant expiry; a renewed grant cannot
reset an existing effect. Rebinding/renewal and distributed fences are not
implemented on this new path. They are refused, not inferred from old approval.
Revocation is checked at admission and after durable intent before invocation.
An operation admitted before a later revocation may already be in flight;
no claim is made that revocation reverses an emitted external request.

Prior intent plus an absent provider object remains unresolved, since a delayed
request could still commit. Observation-only reconciliation can recover a found
object without mutation. Provider results must match the exact target and a
canonical GitHub PR URL. Secret-bearing extras and raw exception text/codes do
not cross this new channel. Historical receipt and delivery behavior is unchanged.

The Linux UID and process drill for this path was retired on 2026-11-22 with
the writable SQLite graph it journaled to. No current proof checks real kernel
denials, caller forgery across UIDs or actual process loss. The remaining
contract tests run in one process against a disposable PostgreSQL project.
Nothing here qualifies production network access, native PostgreSQL authority
integration, provider CLI credentials, arbitrary information flows, other
hosts, or an unattended delivery risk tier.
The server itself refuses startup outside the loopback-only cgroup-v2 profile
(at most 512 MiB, 64 processes and one CPU). It also requires zero permitted,
effective and ambient capabilities, no-new-privileges and unmixed real/effective/
saved/filesystem UIDs. Each accepted peer must meet those process restrictions
and share the broker's cgroup. Missing observations refuse admission.
