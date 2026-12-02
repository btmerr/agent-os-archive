# Fly Stage 1 falsification workbook

Status: executable checklist, 2026-08-27
Author: Fly-migration working session (reports to operator)
Authority: `corpus/research/2026-08-20-fly-execution-migration-plan.md`, Stage 1
("Authority amendment and platform falsification")

**Scope update, 2026-09-24:** The private core migration now follows
[Persistent Linux core](../plans/2026-09-24-persistent-linux-core.md) and
[Backup and local recovery](../plans/2026-09-24-agent-os-backup-and-local-recovery.md).
This workbook's provider observations and prices remain dated August evidence.
Its Managed Postgres drill does not qualify the selected self-managed PG18
core, and SJC recovery does not substitute for a full restore onto each owned
Mac. Add the companion plan's all-data, architecture-compatibility, offline
local restore, and single-writer loss drills before the private cutover.
This update does not restart the separate elastic-worker or commercial
qualification programs.

## How to read this workbook

This workbook turns Stage 1's falsification list into runnable steps. For each
item it gives the exact command or API call, the evidence to record, and the
result that would falsify the plan's assumption.

Each item carries one tag:

- **ANSWERED** — answered now from published docs. The dated citation is in the
  item. No account needed.
- **READY** — the command is written and will run once an owner-provided Fly
  account, token, or billing exists. Nothing here spends money by itself.
- **OWNER-GATED** — needs account creation, billing, credential entry, terms
  acceptance, or capacity requests. Only Brian can do these. Listed again in the
  "Owner action list" at the end.

The plan's two proof lists that Stage 1 must eventually satisfy are the
"Required correctness tests" and "Required containment attacks" sections of the
authority document. The containment attacks are wired into the harness under
`tools/fly-stage1/`.

Nothing in this workbook creates a Fly account, enters a credential, accepts
terms, or spends money. Those are owner-only and are collected at the end.

---

## Part A — Platform falsification items

### A1. Fly organization capacity (machine ceiling)

**Assumption in plan:** "Request a documented organization-capacity increase
before load acceptance" and "Prove at least 100 concurrent Machines after Fly
grants that capacity." The plan needs more than the default ceiling.

**ANSWERED (partial), dated 2026-08-27:** Fly's default is **50 Machines per
organization**, counting started, stopped, and suspended Machines together.
Raising it is a manual request to `billing@fly.io`; there is no self-serve API
to lift it. Sources: Fly community "Is the maximum of 50 machines correct?" and
"Machines limit per org / increasing amount"
(https://community.fly.io/t/is-the-maximum-of-50-machines-correct/26432,
https://community.fly.io/t/machines-limit-per-org-increasing-amount/27076).

**Falsifies the plan if:** Fly declines to grant ~100+ concurrent Machines for a
single-owner org, or attaches conditions (reserved-block purchase, region pin,
review of workload type). The plan's headline "arbitrary parallelism for
Fly-eligible Linux work" depends on this grant.

**READY command (once a token exists) — measure the current ceiling and count:**
```
flyctl orgs list
flyctl machines list --json | jq 'length'          # per app
# org-wide count: sum across apps
for app in $(flyctl apps list --json | jq -r '.[].Name'); do \
  flyctl machines list -a "$app" --json | jq --arg a "$app" 'length as $n | {app:$a, machines:$n}'; done
```

**OWNER-GATED action:** email `billing@fly.io` requesting the org ceiling raised
to the target concurrency (state a number — the plan implies 100+ plus warm
reserve and gate shards, so ask for headroom, e.g. 250). Record the granted
number and any conditions.

**Evidence to record:** granted ceiling, per-app vs per-org scope, any workload
review or reserved-purchase condition, date of grant.

---

### A2. Machine API rate limits and throttling

**Assumption in plan:** "Give each cell a token bucket matching Fly's documented
per-app Machine API limits and honor `429` plus `Retry-After`." "Cell sharding
increases API throughput but does not bypass Fly organization or regional
limits."

**ANSWERED, dated 2026-08-27:** From Fly's Machines API docs
(https://fly.io/docs/machines/api/working-with-machines-api/): the limit is
**1 request per second per action** (Create Machine, Start Machine, etc.) with a
**short-term burst up to 3 req/s per action**; **Get Machine is 5 req/s, burst
10**; app deletions are **100 per minute**. Rate-limit scope is per-action, keyed
by Machine ID or App ID depending on the call. Community guidance codifies the
per-org write throttle (create/delete ~10/min, start/stop ~30/min, list/get
~120/min) and advises client-side token buckets for orgs running 50+ Machines
(https://community.fly.io/t/understanding-fly-io-api-rate-hard-limits/20636).
The docs page fetched did **not** explicitly document the `Retry-After` header,
but community threads confirm a `Retry-After` header is returned on 429.

**Falsifies the plan if:** the real create-rate ceiling is materially below what
the cell design assumes. At burst 3 creates/sec, spinning 100 fresh Machines
(the plan destroys every Machine after its first untrusted job) takes ~33s best
case per action-key before churn; a 1,000-job surge that also destroys 1,000
Machines could be throttle-bound. This is a **design constraint to size against,
not necessarily a blocker** — but if measured throughput is far below documented,
the "launch at Fly's advertised capacity" claim weakens.

**READY probe (once a token exists) — measure real create/delete throughput and
429 behavior against a throwaway app in LAX with the smallest preset:**
```
# create N tiny machines back-to-back, capture 429s and Retry-After
APP=stage1-ratelimit-probe
flyctl apps create "$APP" --org <org>
for i in $(seq 1 20); do \
  curl -s -D - -o /dev/null -X POST \
    "https://api.machines.dev/v1/apps/$APP/machines" \
    -H "Authorization: Bearer $FLY_API_TOKEN" \
    -H "Content-Type: application/json" \
    -d '{"region":"lax","config":{"image":"registry-1.docker.io/library/busybox:latest","guest":{"cpu_kind":"shared","cpus":1,"memory_mb":256},"auto_destroy":true}}' \
    | grep -iE 'HTTP/|retry-after|ratelimit'; done
flyctl apps destroy "$APP" -y
```
Record: observed sustained create rate, first 429 index, `Retry-After` value,
whether the limit is per-app or per-org when two apps run in parallel.

**Evidence to record:** measured create/s, delete/s, 429 onset, Retry-After
seconds, per-app vs per-org confirmation.

---

### A3. LAX / SJC region availability

**Assumption in plan:** "Run active control instances in LAX and deploy dormant
recovery capacity in SJC." "Primary region is LAX; SJC is overflow and
disaster-recovery capacity."

**ANSWERED, dated 2026-08-27:** Both **LAX (Los Angeles)** and **SJC (San Jose)**
are listed active Fly regions and both are marked as able to host Managed
Postgres clusters (https://fly.io/docs/reference/regions/). No paid-plan-only or
launch-permission restriction is documented for either. Regional *capacity* for
a given Machine size is a runtime concern, not a listing concern — Fly's own
"Machine Placement and Regional Capacity" guide notes capacity can vary.

**Falsifies the plan if:** at provisioning time LAX or SJC cannot place the
required Machine size (e.g. performance presets scarce in one region), or Managed
Postgres is unavailable in the chosen region despite the listing. Two LAX
replicas guard against host loss, not regional loss — the plan already states
this; SJC being genuinely available for failover is the load-bearing claim.

**READY probe (once a token exists):**
```
flyctl platform regions                       # confirm lax, sjc present + names
# attempt a smallest-preset create in each; confirm placement, then destroy
flyctl machine run busybox --region lax --vm-size shared-cpu-1x -a <probe-app> -- sleep 1
flyctl machine run busybox --region sjc --vm-size shared-cpu-1x -a <probe-app> -- sleep 1
# for the real preset the control services need (e.g. performance-1x), repeat
```
Record whether each region accepts the *actual* preset the control plane and
warm-reserve workers will use, not just the smallest.

**Evidence to record:** `platform regions` output showing lax+sjc, successful
placement of the real preset in each, any "no capacity in region" error.

---

### A4. Managed Postgres recovery behavior

**Assumption in plan:** "document whether database recovery is restore-based or
provider-managed; do not imply automatic regional failover without proof." Plan
targets "RPO ≤5 minutes and RTO ≤60 minutes ... until a full drill proves them."

**ANSWERED, dated 2026-08-27:** Fly Managed Postgres (MPG) restore is
**restore-into-a-new-cluster**, not in-place. `fly mpg restore` "restores a
Managed Postgres cluster from a backup or a point in time into a new cluster,
leaving the source cluster unchanged." It supports **point-in-time recovery** via
`--pitr-time` (RFC3339), bounded by the cluster's PITR window, or `--backup-id`
(https://fly.io/docs/flyctl/mpg-restore/). All MPG plans include "high
availability, backups, and connection pooling" with "automatic failover"
(https://fly.io/docs/mpg/). Crucially: the restore command documents **no region
flag** — restore appears to target the same org and likely the same region, so
**cross-region DR restore is unproven from docs**. Fly does **not** publish an
RPO/RTO number for MPG, and the PITR recovery-window length is not stated on the
public page (community thread "Managed Postgres Backup Recovery Window" exists but
the window is account/plan-dependent:
https://community.fly.io/t/managed-postgres-backup-recovery-window/25903).

**Falsifies the plan if:** (a) MPG offers no cross-region restore, so the SJC
disaster-recovery story needs an app-level WAL-shipping or logical-replication
design the plan has not specified; (b) the PITR window is shorter than the
RPO ≤5 min target; (c) "automatic failover" is only within-region HA, meaning a
LAX regional loss requires a manual restore (RTO measured in the tens of
minutes), which the plan must own explicitly.

**READY drill (once a cluster exists) — this is Stage 3/10 work but the probe is
defined here:**
```
flyctl mpg list
flyctl mpg status <cluster>                    # confirm HA topology, region
# write a marker row, note the time, wait, then PITR-restore to just after it:
flyctl mpg restore <cluster> --pitr-time <RFC3339> --name stage1-pitr-probe
# measure: does the restored cluster contain the marker? what region did it land?
# time the whole restore to get an RTO data point.
```

**OWNER-GATED action:** provisioning an MPG cluster costs money (Basic $38/mo);
it needs billing. See cost model, item C4.

**Evidence to record:** HA topology (in-region replica count), whether restore
can target SJC, measured PITR window length, measured restore wall-clock (RTO
data point), whether failover is automatic or manual for regional loss.

---

### A5. Tigris object-store semantics

**Assumption in plan:** "Upload to random staging keys, enforce size limits,
verify checksums, then atomically commit the immutable object reference in
Postgres." "Refuse overwrite and unsupported multipart paths." "Treat presigned
URLs as replayable bearer credentials until expiry."

**ANSWERED, dated 2026-08-27:** Tigris (Fly's object-storage extension) is
S3-compatible with **strong consistency** and supports **conditional writes**.
`If-None-Match: "*"` on PUT writes **only if the object does not already exist**,
atomically, returning **412 Precondition Failed** if it does — this is exactly the
"refuse overwrite" primitive the plan needs. `If-Match: <etag>` gives
compare-and-swap. Conditional checks "always evaluate against the latest state"
(https://www.tigrisdata.com/docs/objects/conditionals/). **Gap:** the docs page
does **not** state whether conditional headers apply to `CompleteMultipartUpload`.
The plan's "refuse ... unsupported multipart paths" is prudent precisely because
this is undocumented and must be tested.

**Falsifies the plan if:** conditional PUT is not honored on multipart completion
(so a large candidate/evidence bundle uploaded via multipart cannot get the same
overwrite protection), or strong consistency does not hold for the bucket
location type chosen (Tigris notes global/dual-region buckets are strongly
consistent only within a region — the plan should pin a single-region or
multi-region strongly-consistent bucket).

**READY probe (once a Tigris bucket + keys exist), S3 API:**
```
export AWS_ENDPOINT_URL=https://t3.storage.dev
# 1. conditional create — second write must 412
aws s3api put-object --bucket <b> --key probe/x --body /tmp/a --if-none-match '*'
aws s3api put-object --bucket <b> --key probe/x --body /tmp/b --if-none-match '*'   # expect 412
# 2. multipart + conditional — does complete honor if-none-match?
#    (create-multipart-upload, upload-part, complete-multipart-upload with a
#     precondition and observe whether it is enforced)
# 3. presigned URL replay — generate, use twice, confirm both succeed pre-expiry
aws s3 presign s3://<b>/probe/x --expires-in 120
```

**OWNER-GATED action:** creating a Tigris bucket requires the extension attached
to a Fly org (billing surface). See cost model, item C5.

**Evidence to record:** 412 on second conditional PUT (yes/no), multipart+
conditional behavior, whether presigned URLs replay before expiry (they should —
confirms the plan's "replayable bearer" treatment), chosen bucket consistency
mode.

---

### A6. Provider terms of service

**Assumption in plan:** Fly is an acceptable host for running AI-agent-generated
Linux code in isolated Machines.

**ANSWERED, dated 2026-08-27:** Fly's Acceptable Use Policy
(https://fly.io/legal/acceptable-use-policy/) prohibits **cryptomining** and any
use that "negatively impacts Fly.io, other customers, or third parties," and
forbids Customer Data containing "viruses, worms or other malicious ... codes."
It is **silent** on running untrusted or AI-agent-generated code in sandboxes —
neither permitted nor forbidden by name; Fly directs case-specific questions to
`abuse@fly.io`. Fly's own "shared responsibility" doc
(https://fly.io/docs/security/shared-responsibility/) puts in-guest containment
on the customer, which is consistent with the plan's Firecracker-is-not-in-guest
stance. Fly explicitly reserves the right to suspend accounts "in its sole
discretion" (https://fly.io/legal/terms-of-service/).

**Falsifies the plan if:** Fly, on inquiry, treats agent-executed third-party
code (e.g. arbitrary GitHub repos a mission clones) as prohibited or requiring
prior approval, or the "sole discretion" suspension risk is judged unacceptable
for a system that must not lose authority mid-mission. The plan's workload is
mostly owner-authored specs against owner repos, which lowers this risk — but a
public product later broadens it.

**OWNER-GATED action:** email `abuse@fly.io` (or Fly sales for a written
assurance) describing the workload — "isolated Firecracker Machines running
code produced by AI coding agents against the account owner's own repositories,
default-deny egress" — and get confirmation this is permitted. Record the reply.

**Evidence to record:** Fly's written answer, any approval condition, whether a
paid support tier is needed for a binding answer.

---

## Part B — Linux containment falsification

This is the plan's hard gate: "If exact production-image containment cannot pass,
Fly execution remains unavailable." The harness lives at `tools/fly-stage1/`.

### B1. Container runtime availability on this Mac

**ANSWERED, dated 2026-08-27:** `docker` (Engine 29.6.1) and `colima` are
installed at `/opt/homebrew/bin`. **`colima` is not running** (its VM is
stopped; the active Docker context is `colima-sweqb`). `podman` and `nerdctl`
are **not** installed. So a Linux container *can* be built and run locally once
the colima VM is started, but the harness is written to **not** auto-start it.

**To make the harness runnable (owner or operator, one command, no install):**
```
colima start                 # boots the existing colima VM; then `docker info` works
# OR, if a fresh VM is wanted:  colima start --cpu 2 --memory 4
```
If colima is undesired, Docker Desktop or `podman machine init && podman machine
start` also work. **Do not install a new runtime without owner say-so** — one is
already present; it only needs starting.

### B2. Production execution image draft

The plan's "Linux containment prerequisite" is realized as a draft Dockerfile at
`tools/fly-stage1/Dockerfile`. It encodes: read-only root intent, a dedicated
non-root UID with empty supplementary groups, no setuid binaries, no Docker
socket, no embedded credentials, and named writable mounts only. It is a
**draft** — the digest-pinned base and seccomp/cgroup enforcement are applied at
*run* time (Fly Machine config + the harness run flags), not bakeable into the
Dockerfile alone. Comments in the file mark each plan requirement.

### B3. Containment attack checklist

The plan's "Required containment attacks" list is encoded as a runnable skeleton
at `tools/fly-stage1/attack_checklist.sh`. Each attack is a labeled function that
runs inside a locally started container and asserts the escape is **denied**. The
script is a **skeleton**: every check prints PASS/FAIL/SKIP and the checks that
need Fly-specific kernel features or the broker mTLS boundary are marked SKIP with
the reason. It is safe to run locally — it only probes the container it starts and
tears it down.

Attacks covered (from the plan): filesystem read/write escape; namespace,
process, IPC, socket, and supervisor escape; credential and bootstrap inspection;
direct IPv4/IPv6 and DNS egress; fork/process/storage/output bombs; cross-job and
stale-attempt access (marked SKIP — needs the controller/fence, out of local
scope). Run:
```
tools/fly-stage1/attack_checklist.sh            # after: colima start
```

### B4. Kernel feature validation on Fly (OWNER-GATED / READY)

The plan requires proving Fly Machines expose seccomp, all namespaces, cgroup v2
CPU/memory/pids/io controllers, `no_new_privs`, and `/proc` restrictions. The
harness's checks are written to run **identically** inside a Fly Machine once one
exists — same script, different host. This is the "exact production image"
requirement: the *same* OCI digest that runs locally must run on Fly and pass.

**READY step (once a token + image registry exist):**
```
# build, push the pinned image, boot one Machine from that exact digest, run the
# checklist inside it, compare to the local run:
flyctl machine run <registry>/agentos-exec@sha256:<digest> \
  --region lax --vm-size shared-cpu-1x -a stage1-containment \
  --entrypoint /opt/fly-stage1/attack_checklist.sh
```

---

## Part C — Cost model

All figures from Fly's public pricing (https://fly.io/docs/about/pricing/) and
Managed Postgres pricing (https://fly.io/docs/mpg/), both fetched **2026-08-27**,
plus Tigris pricing (https://www.tigrisdata.com/docs/pricing/, values via search
2026-08-27). Fly does not print an "effective date" on the pricing page; treat
every number as "as observed 2026-08-27" and re-check before commitment. Compute
prices vary slightly by region; the pricing page quoted Amsterdam examples, and
LAX (North America) egress is the $0.02/GB tier.

### C1. Control services (LAX active + SJC dormant)

The Cloud-authority section lists these separate services: Control API, graph
writer, scheduler/reconciler, model broker, artifact relay, GitHub fetch, GitHub
delivery, webhook ingress. That is **8 logical services**. The plan wants two LAX
replicas of the active control set for host-loss protection, plus dormant SJC
capacity.

Assume each active service runs on `shared-cpu-1x` / 512MB–1GB. Published
`shared-cpu-1x` 256MB ≈ **$1.94/mo**; 512MB ≈ **$3.89/mo**; 1GB ≈ **$5.70/mo**
(shared-cpu-1x base + RAM at ~$5/GB/30d). Using 512MB as a working figure:

| Component | Count | Unit/mo | Subtotal/mo |
|---|---|---|---|
| Active control services, LAX | 8 | $3.89 | $31.12 |
| Second LAX replica (HA) | 8 | $3.89 | $31.12 |
| Dormant SJC recovery (stopped rootfs, ~1GB each) | 8 | $0.15/GB → ~$0.15 | $1.20 |
| Dedicated IPv4 (webhook ingress, public) | 1 | $2.00 | $2.00 |
| **Control-plane subtotal** | | | **~$65/mo** |

Dormant SJC as *stopped* Machines is nearly free ($0.15/GB rootfs/30d); if SJC
must run warm, add another ~$31/mo. Note the plan keeps SJC dormant, so the low
figure applies.

### C2. Worker cells and warm reserve

Plan: four worker-cell apps (2 LAX, 2 SJC), each keeping "two never-used stopped
Machines per certified image" as warm reserve. Warm reserve is **stopped** →
rootfs-priced only.

| Component | Count | Unit/mo | Subtotal/mo |
|---|---|---|---|
| Warm reserve, stopped (2/cell × 4 cells × ~1GB rootfs) | 8 | $0.15 | $1.20 |
| **Warm-reserve subtotal** | | | **~$1.20/mo** |

Warm reserve is negligible when stopped. The real worker cost is per-execution
(C3).

### C3. Per-Machine execution at mission volume

Every attempt runs a fresh Machine, destroyed after one job. Cost = preset rate ×
seconds alive. Using `shared-cpu-1x` 1GB at ~**$0.00000217/sec** (≈$5.70/mo /
2.63M sec):

| Scenario | Machines/mo | Avg life | Compute/mo |
|---|---|---|---|
| Light: 500 attempts, 10 min each | 500 | 600s | ~$0.65 |
| Moderate: 5,000 attempts, 10 min each | 5,000 | 600s | ~$6.51 |
| Heavy: 30,000 attempts, 15 min each | 30,000 | 900s | ~$58.6 |

Execution compute is **cheap** relative to the always-on control plane and
Postgres. Even 30k missions/mo of shared-cpu-1x is under $60. If workers need
`performance-1x`/2GB (~$32/mo → ~$0.0000122/sec), the moderate case rises to
~$37/mo and heavy to ~$330/mo. **The preset choice dominates; pin it early.**
Add per-Machine boot overhead (each destroyed-after-one-job Machine pays for its
own boot seconds — at 30k Machines even 20s of boot each is 600k sec ≈ $1.3 at
shared-1x, negligible; but it multiplies the API-throttle pressure in A2).

### C4. Managed Postgres

**Contradiction with plan flagged.** MPG's cheapest plan is **Basic $38/mo**
(shared-2x/1GB), storage **$0.28/GB/mo**. For an authority database wanting HA +
PITR headroom, **Launch ($282/mo, performance-2x/8GB)** or **Scale ($962/mo)** is
realistic. This is the **single largest recurring line item** and it is *always
on*. The plan's operator review (point 4) already flags that a cost figure
belongs before adopting `unlimited` — this is why: Postgres alone can be
$282–$962/mo before a single mission runs.

| Plan | Spec | $/mo |
|---|---|---|
| Basic | shared-2x, 1GB | $38 |
| Launch | perf-2x, 8GB | $282 |
| Scale | perf-4x, 32GB | $962 |
| Storage | per GB | $0.28 |

### C5. Tigris object storage

**$0.02/GB/mo storage, ZERO egress**, first 5GB free; first 10,000 Class A +
100,000 Class B requests free (https://www.tigrisdata.com/docs/pricing/, via
search 2026-08-27). Source/candidate/log/evidence bundles are the payload.

| Scenario | Stored | $/mo |
|---|---|---|
| 100 GB bundles | 100 GB | ~$1.90 (after 5GB free) |
| 1 TB bundles | 1,000 GB | ~$19.90 |

Tigris is **cheap and egress-free** — this is a genuine advantage over S3 for a
system that repeatedly downloads bundles into fresh Machines. **This contradicts
any plan assumption that object egress is a cost driver — it is not, on Tigris.**

### C6. Network egress

Fly egress NA/EU **$0.02/GB**; private cross-region (LAX↔SJC) **$0.006/GB**
(https://fly.io/docs/about/pricing/, 2026-08-27). Worker→Tigris and worker→broker
traffic on the private 6PN is cross-region-priced or free within region. Egress is
a minor line unless missions pull large external artifacts through the relay.

### C7. Rolled-up monthly estimate (single-owner, moderate volume)

| Bucket | Low | Realistic |
|---|---|---|
| Control plane (C1) | $65 | $65 |
| Warm reserve (C2) | $1 | $1 |
| Execution compute (C3, moderate) | $7 | $37 (perf preset) |
| Managed Postgres (C4) | $38 | $282 |
| Tigris (C5) | $2 | $20 |
| Egress (C6) | $2 | $10 |
| **Total** | **~$115/mo** | **~$415/mo** |

**Order-of-magnitude answer for the `unlimited`-budget decision (plan operator
review point 4): a few hundred dollars a month at moderate volume, dominated by
always-on Managed Postgres, not by execution.** Heavy volume (30k missions,
perf presets, Scale Postgres) pushes toward **$1,300–$1,600/mo**. None of it is
execution-runaway; the anomaly circuit breaker guards the tail. The line to watch
is **Postgres tier**, chosen once and paid every month.

**Pricing that contradicts plan assumptions:**
1. **Object egress is not a cost** — Tigris egress is $0. Any plan text treating
   bundle download/upload as an egress cost driver is wrong (in the plan's favor).
2. **Execution is cheap; the always-on authority is the cost.** The plan's
   emphasis on per-attempt cost ceilings is right for safety but the *dollar*
   risk is the standing Postgres + control plane, not the Machines.
3. **Managed Postgres HA is expensive** ($282+/mo for a performance tier). The
   plan's "logically equivalent Postgres backend" is not a cheap swap for the
   SQLite file; it is the biggest new recurring cost and deserves an explicit
   owner sign-off before Stage 3.

---

## Part D — Owner action list (minimal, ordered)

Only Brian can do these. Each blocks the READY items above. Nothing here should
be done by an agent.

1. **Create/confirm a Fly.io organization.** Console: https://fly.io/dashboard →
   confirm the org name. Hand back: the org slug.
2. **Accept Fly Terms of Service + AUP for this org** (done implicitly at signup;
   confirm no separate acceptance is pending). Hand back: confirmation.
3. **Create a scoped deploy/Machines API token.** Console: Account → Access
   Tokens, or `flyctl tokens create ...`. Scope it to the org, prefer a
   deploy-scoped token over a personal all-org token. Hand back: the token stored
   where the working session can reach it under an env var
   (e.g. `FLY_API_TOKEN`), **not** pasted into chat.
4. **Email `billing@fly.io`** requesting the org Machine ceiling raised from the
   default 50 to the target (recommend ~250 for 100 concurrent + reserve + gate
   shards). Hand back: granted number + any conditions.
5. **Email `abuse@fly.io`** (or Fly sales) for written confirmation that running
   AI-agent-authored code in isolated Machines against the owner's own repos,
   default-deny egress, is permitted. Hand back: the reply.
6. **Attach billing / a payment method** to the org (needed for MPG + Tigris +
   any performance presets). Hand back: confirmation billing is active.
7. **Provision a throwaway Managed Postgres cluster** (Basic $38/mo is enough for
   the recovery drill A4) in LAX. Hand back: cluster name + region, so the PITR
   drill can run. Destroy after the drill.
8. **Create a Tigris bucket** via the Fly extension, single-region or
   multi-region strongly-consistent, plus a scoped S3 keypair. Hand back: bucket
   name + endpoint + keys under env vars (not chat).
9. **Start the local container runtime for the harness:** `colima start` (already
   installed; just stopped). No install needed. Hand back: `docker info` succeeds.

Items 1–3 unblock A1/A2/A3 probes. Item 6 unblocks A4/A5/C4/C5. Items 4–5 are
async emails that can run in parallel. Item 9 unblocks the containment harness now.

---

## Part E — Currency check (plan assumptions the last week may have invalidated)

Every item cites file evidence from this worktree.

### E1. "Keep Brain disabled" — likely already false in the running system

Plan (Summary + Locked assumptions): "Keep Brain disabled" / "Brain remains
disabled until separately approved." **Evidence:** the policy *default* is off
(`agentos/policy.py:431`, `brain.enabled` bool default `False`), **but** the
user's memory index records the operator Brain as **live** ("operator brain 1a+1b
LIVE (/brain, AGENTOS_BRAIN=on)"), and recent commits are actively repairing Brain
projections and truth (`0c066706` "Extract Brain projection helpers",
`f0d2d093` "Repair Brain attention and queue projections", `83a82ec1` "fix:
repair Brain truth"). **Impact:** if Brain is running in production, the plan's
trusted-computing-base list and the "controller/graph-writer compromise = root
compromise" statement must account for a Brain component that can act
autonomously (`brain.autonomy` policy key, `policy.py:419`). The migration must
decide whether Brain moves to Fly, stays Mac-only, or is disabled for the cutover.
**Action for operator: confirm the live `AGENTOS_BRAIN` serve flag** — I could not
read the running serve env from an isolated worktree.

### E2. Service decomposition has started but the monolith is intact

Plan (Cloud authority): assumes Control API / graph writer / scheduler / broker /
delivery as separable services. **Evidence:** `agentos/service.py` is still
**14,420 lines** (measured today). The decomposition is *in progress*:
`DeliveryCoordinator` was relocated to `agentos/delivery.py` **today,
2026-08-27** (commit `6c21501d`, "D1b, move-only", 599 lines), and
`MergeGrantAuthority` was extracted to `agentos/merge_grant.py` (`eb0d0fbc`).
**Impact:** the plan's service-split mapping in "Cloud authority" is now partly
real for **delivery** and **merge-grant**, which sharpens the mapping — the
"GitHub delivery service" boundary the plan wants already has a code seam
(`agentos/delivery.py`). The operator-review point 2 ("prerequisite the service
decomposition") is being acted on; the workbook should track `service.py` line
count as the decomposition proceeds. The other six services (control API, graph
writer, scheduler, broker, fetch, webhook ingress) are **not yet extracted**.

### E3. Remote execution (`hosts.json`) now exists and is live

Plan (Stage 10): lists "Delete production ... SSH placement, `hosts.json`, ...
local worker supervision" as a *future* cutover step, implying it exists.
**Evidence:** `agentos/runner/remote.py` is a live SSH runner lane
("Owner-managed SSH runner lane"), and `corpus/notes/2026-08-08-remote-host-tier-
decision.md` records an **owner decision (2026-08-08)** running Seatbelt-over-SSH
as an **interim** isolation tier, with a **mechanical sunset 2026-10-15** and a
stated successor of "microVM/container-class isolation (guest-kernel boundary)."
**Impact:** the Fly migration *is* the plan of record for that successor tier —
the remote-host decision explicitly names "microVM/container-class" as the
successor, which Fly Firecracker satisfies. The two documents should cross-
reference: the 2026-10-15 sunset is a **real deadline** that the Fly containment
proof (Part B) could satisfy, or which will otherwise force a decision. The plan
does not currently mention this sunset; it should.

### E4. Delivery coordinator extraction changes the "delivery service" mapping

Plan (Cloud authority): "GitHub delivery service: separate write-capable App and
no arbitrary Git command surface." **Evidence:** as of today the delivery logic
lives in `agentos/delivery.py` (`6c21501d`, 599 lines), separated from the
monolith. **Impact:** the plan's target "GitHub delivery service" now has a
concrete source boundary to lift; the migration mapping for delivery is more
advanced than the 2026-08-20 plan assumed (the plan was written the same day D1a
merged; D1b landed a week later). Minor but concrete: update the plan's service
inventory to point the delivery box at `agentos/delivery.py`.

### E5. Merge-grant authority is now its own module

**Evidence:** `agentos/merge_grant.py` (`eb0d0fbc`, `MergeGrantAuthority`).
**Impact:** the plan's GitHub-authority section ("The delivery request binds
repository, base, reviewed candidate, plan, verification, review, approval,
branch, and one external-effect key") maps onto this extracted authority; the
external-effect-key / one-delivery contract has a home. Not a contradiction — a
sharpening of where the delivery-fencing logic lives.

### E6. No change: consumer states and six Build states

Plan keeps six Build states unchanged. **Evidence:** the states are still the
canonical set (the plan lists them; no code change contradicts this). No currency
issue — noted for completeness so the operator knows this was checked.

---

## Appendix — items answerable only with an account (index)

| Item | Tag | Blocks on |
|---|---|---|
| A1 capacity grant | OWNER-GATED | billing@fly.io email |
| A2 rate-limit measurement | READY | API token |
| A3 region placement of real preset | READY | API token |
| A4 Postgres PITR/restore drill | OWNER-GATED | MPG cluster (billing) |
| A5 Tigris conditional/multipart/presign | OWNER-GATED | Tigris bucket (billing) |
| A6 terms confirmation | OWNER-GATED | abuse@fly.io email |
| B4 Fly kernel-feature parity | READY | token + pushed image |

ANSWERED-now items: A1 (default ceiling), A2 (documented limits), A3 (region
listing), A4 (restore semantics), A5 (conditional-write semantics), A6 (AUP
text), B1 (local runtime), plus the full cost model (Part C).

---

## Stage-1 probe results (2026-08-28, live account)

Owner completed 2026-08-28: Fly login (org `personal`, dashboard slug
`<owner>`), billing attached, flyctl authenticated on the operator
laptop. Owner ruling: no Machine-ceiling raise at this stage (A1's
billing@ email deferred); the default 50-Machine ceiling is the working
envelope for stage 1. Owner also created a Sprite successfully from the
dashboard — Fly's Sprites product (purpose-built agent sandboxes) should
be evaluated against plain Machines as the execution primitive before
stage 2 commits to the Machines API.

Probe evidence, run via the authenticated CLI session against throwaway
app `agentos-stage1-probe`:

- **A3 ANSWERED (smallest preset):** both `lax` and `sjc` accepted
  `shared-cpu-1x` busybox Machines on the first attempt; no capacity
  errors. The real control-plane preset (performance-1x) remains to be
  probed before stage 2.
- **Boot latency:** cold `flyctl machine run` create-to-started in `lax`
  measured **6.1s wall** including CLI overhead — comfortably inside the
  plan's worker spin-up assumptions.
- **A1 census:** 1 app, 0-2 concurrent probe Machines, all
  auto-destroyed (`--rm`). Default ceiling 50 stands per the owner
  ruling above.
- **A2 DEFERRED:** the raw 429/Retry-After measurement needs a token in
  `FLY_API_TOKEN` for direct Machines-API calls; the CLI session does
  not expose one for curl. Re-run the Part A probe when a scoped token
  is minted. CLI-level sequential creates showed no throttling at probe
  volume (N<5).

All probe Machines self-destroyed; the throwaway app persists (empty,
free) for follow-up probes.

---

## Gate-offload PoC results (2026-08-28 evening, live run)

The deploy gate's test load can leave the Mac. Evidence from a real run:

- **Image:** python:3.14-slim + cryptography/httpx/textual + a clean
  origin/main tree, built for linux/amd64 (Apple-silicon builds are
  rejected by Fly — build with `--platform linux/amd64`), pushed as
  `registry.fly.io/agentos-stage1-probe:gate-poc-amd64` (179MB).
- **Run:** gate shard 5 (16 modules, 502 tests) on one `performance-8x`
  Machine in LAX: **102.8s test wall, ~115s machine lifetime** including
  create, boot, and auto-destroy. Cost ≈ one cent.
- **Extrapolation:** ten shards on ten Machines run the full gate in
  ~3-4 minutes wall for well under a dollar, with zero laptop load —
  which also deletes the pure-wedge (failed==wedged) verdicts that load
  contention produces on the Mac.
- **Parity delta (item B4, now with data):** 485/502 tests pass on
  Linux unmodified. The 17 failures cluster: 7 in test_service_loop
  (macOS sandbox-exec containment-spawn assumptions), 2 in
  test_deslop_emitter churn windows (date-window comparison differs on
  the Linux image), plus similar environmental errors. Remote-gate
  design therefore needs a lane split: Linux-clean modules on Fly,
  the macOS-specific remainder pinned to the Mac shard until ported.
- **A2 rate-limit probe (token in place):** 15 back-to-back raw
  Machines-API creates returned 15× HTTP 200 — no 429, no Retry-After
  at this volume. The launch queue can start simpler than the
  documented 1 req/s/action limit implied; keep 429 handling anyway.
- All probe Machines auto-destroyed; zero residue.

Next steps: wire a `fly-gate` shard runner the deploy driver can
dispatch (Linux-clean lanes first), port or pin the 17 parity failures,
and evaluate Sprites vs Machines for the execution cell.
