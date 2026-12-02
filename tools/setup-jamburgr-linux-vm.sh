#!/usr/bin/env bash
# setup-jamburgr-linux-vm.sh -- converge jamburgr (Apple Silicon Mac) onto a
# declared Lima guest configuration: the substrate test for the microVM-class
# isolation tier (successor named in
# corpus/notes/2026-08-08-remote-host-tier-decision.md, idea 01KZCG18PW7J).
#
# WHAT THIS BUILDS
#   A Linux (Ubuntu LTS, arm64) guest under Apple's Virtualization.framework
#   via Lima's vz backend: a real guest-kernel boundary, shaped like a rented
#   Linux server (systemd + sshd), with NO host filesystem mounts and SSH
#   reachable only through localhost -- the rehearsal for moving mission
#   execution to rented metal/containers later.
#
#   Note on terms: this is a lightweight full VM, not a Firecracker microVM --
#   Firecracker/Cloud Hypervisor/Kata need KVM, which macOS does not have.
#   The per-workload microVM experiment on macOS is Apple's open-source
#   `container` tool (github.com/apple/container, one minimal VM per
#   container); see NEXT STEPS printed at the end. For AOS purposes both give
#   the same property that matters: the mission kernel is not the host kernel.
#
# WHAT THIS IS NOT
#   This script does not activate the guest as Agent OS dispatch capacity and
#   does not change hosts.json, routing, or containment. It only converges the
#   guest's own configuration and its dispatch-key authorization. See
#   corpus/notes/2026-08-08-jamburgr-operations-runbook.md.
#
# CONVERGENCE MODEL
#   Every stage compares the guest's OBSERVED state to the DECLARED desired
#   state and only mutates on drift. A missing guest is created with the
#   declared state. An existing guest is reconciled through Lima's
#   noninteractive edit flags for CPU, memory, forwarded port, and disk
#   growth; a larger existing disk satisfies the declared minimum and is
#   never shrunk. Wrong VM type, unexpected mounts, or a configuration this
#   script cannot structurally interpret all refuse with the observed drift
#   and a recovery action -- never a stop/delete/recreate of guest data.
#
# USAGE (run ON jamburgr, as btmerr; passwordless sudo already granted):
#   scp this file over, then:
#     DISPATCH_PUBKEY_FILE=/path/to/new_key.pub \
#     DISPATCH_PUBKEY_FINGERPRINT='SHA256:...' \
#     bash setup-jamburgr-linux-vm.sh
#   Re-runnable: every stage is idempotent and reconciles rather than repeats.
#
# TUNABLES (env overrides):
VM_NAME="${VM_NAME:-agentvm}"
VM_TYPE="${VM_TYPE:-vz}"
CPUS="${CPUS:-4}"
MEM_GIB="${MEM_GIB:-8}"
DISK_GIB="${DISK_GIB:-60}"                 # declared MINIMUM; larger is fine
SSH_FWD_PORT="${SSH_FWD_PORT:-2222}"       # guest:22 -> 127.0.0.1:<port>
INSTALL_NODE="${INSTALL_NODE:-1}"          # Node 22 in guest (engine CLIs need it)
AUTOSTART="${AUTOSTART:-1}"                # LaunchAgent: start VM at login
DISPATCH_PUBKEY_FILE="${DISPATCH_PUBKEY_FILE:-}"
DISPATCH_PUBKEY_FINGERPRINT="${DISPATCH_PUBKEY_FINGERPRINT:-}"
DISPATCH_PROOF="${DISPATCH_PROOF:-}"
CHALLENGE_TTL_SECONDS="${CHALLENGE_TTL_SECONDS:-900}"

set -euo pipefail

say()  { printf '\n==> %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die()  { printf 'FATAL: %s\n' "$*" >&2; exit 1; }

SSH_FWD_HOST="127.0.0.1"
LAUNCH_LABEL="org.lima.${VM_NAME}"
LAUNCH_PLIST="$HOME/Library/LaunchAgents/${LAUNCH_LABEL}.plist"
KEY_MARK_BEGIN="# BEGIN agentos-dispatch-key (managed by setup-jamburgr-linux-vm.sh -- do not hand-edit this block)"
KEY_MARK_END="# END agentos-dispatch-key"
LEGACY_SENTINEL="# jamburgr-legacy-key (owner-reviewed, keep, unmanaged)"
CHALLENGE_FILE=".agentos-dispatch-challenge"
AUTH_KEYS_FILE=".ssh/authorized_keys"

WORKDIR=$(mktemp -d "${TMPDIR:-/tmp}/jamburgr-vm-setup.XXXXXX")
trap 'rm -rf "$WORKDIR"' EXIT

# ---- normalizer/planner: structural, unit-tolerant, fail-closed -----------
# Reads the desired-state record and `limactl list --format json` output for
# one instance, normalizes cpus/memory/disk across the schema/unit variants
# Lima has shipped (top-level convenience fields vs nested `config`; IEC size
# strings like "8GiB" vs raw byte integers), and emits one JSON plan. Any
# field it cannot structurally interpret makes the whole plan an "error" --
# this script never guesses at an unrecognized shape.
PLANNER="$WORKDIR/plan.py"
cat > "$PLANNER" <<'PY'
import json, sys

def parse_size_bytes(value):
    """Accepts an IEC/SI size string ("60GiB", "60GB", "60G"), a bare
    number (assumed already bytes), or a float/int GiB count. Returns an
    int byte count, or None if the shape is not recognized."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # Bare numbers under this key are ambiguous between "GiB" (create
        # flags) and "bytes" (some list-json fields). Treat values below a
        # generous 4096 threshold as GiB counts (no real guest configures
        # less than a handful of GiB in raw bytes-as-int form) and larger
        # values as raw bytes -- both branches produce an exact byte count.
        return int(value * (1024 ** 3)) if value < 4096 else int(value)
    if isinstance(value, str):
        s = value.strip()
        for suffix, mult in (
            ("GiB", 1024 ** 3), ("MiB", 1024 ** 2), ("KiB", 1024),
            ("GB", 1000 ** 3), ("MB", 1000 ** 2), ("KB", 1000),
            ("Gi", 1024 ** 3), ("Mi", 1024 ** 2), ("Ki", 1024),
            ("G", 1024 ** 3), ("M", 1024 ** 2), ("K", 1024),
        ):
            if s.endswith(suffix):
                num = s[: -len(suffix)].strip()
                try:
                    return int(float(num) * mult)
                except ValueError:
                    return None
        try:
            return int(float(s))
        except ValueError:
            return None
    return None

def first_present(*candidates):
    for c in candidates:
        if c is not None:
            return c
    return None

def normalize(doc):
    """Structurally reads one `limactl list --format json` record across
    schema variants: fields live either at the top level or nested under
    `config` (both shapes have shipped). Returns a normalized dict or a
    dict with an "error" key when a required field cannot be interpreted."""
    if not isinstance(doc, dict):
        return {"error": "top-level JSON is not an object"}
    config = doc.get("config") if isinstance(doc.get("config"), dict) else {}

    vm_type = first_present(doc.get("vmType"), config.get("vmType"))
    if not isinstance(vm_type, str) or not vm_type:
        return {"error": "vmType field missing or unrecognized"}

    cpus_raw = first_present(doc.get("cpus"), config.get("cpus"))
    try:
        cpus = int(cpus_raw)
    except (TypeError, ValueError):
        return {"error": "cpus field missing or unrecognized"}

    mem_bytes = parse_size_bytes(first_present(doc.get("memory"), config.get("memory")))
    if mem_bytes is None:
        return {"error": "memory field missing or unrecognized"}

    disk_bytes = parse_size_bytes(first_present(doc.get("disk"), config.get("disk")))
    if disk_bytes is None:
        return {"error": "disk field missing or unrecognized"}

    mounts_raw = config.get("mounts", doc.get("mounts"))
    if mounts_raw is None:
        mounts_raw = []
    if not isinstance(mounts_raw, list):
        return {"error": "mounts field unrecognized (not a list)"}
    mounts = []
    for m in mounts_raw:
        if not isinstance(m, dict) or "location" not in m:
            return {"error": "a mounts entry is missing 'location'"}
        mounts.append(m["location"])

    ports_raw = config.get("portForwards", doc.get("portForwards"))
    if ports_raw is None:
        ports_raw = []
    if not isinstance(ports_raw, list):
        return {"error": "portForwards field unrecognized (not a list)"}
    ports = []
    for p in ports_raw:
        if not isinstance(p, dict):
            return {"error": "a portForwards entry is not an object"}
        ports.append({
            "guestPort": p.get("guestPort"),
            "hostPort": p.get("hostPort"),
            "hostIP": p.get("hostIP"),
        })

    status = doc.get("status")

    return {
        "vm_type": vm_type,
        "cpus": cpus,
        "memory_bytes": mem_bytes,
        "disk_bytes": disk_bytes,
        "mounts": mounts,
        "ports": ports,
        "status": status if isinstance(status, str) else None,
    }

def plan(desired, current):
    if "error" in current:
        return {"outcome": "malformed", "reason": current["error"]}

    blocking = []
    if current["vm_type"] != desired["vm_type"]:
        blocking.append(
            f"vm_type is {current['vm_type']!r}, declared is "
            f"{desired['vm_type']!r} (changing vm_type requires recreation)")
    if current["mounts"]:
        blocking.append(
            "unexpected host mounts present: "
            + ", ".join(current["mounts"])
            + " (declared state has no host mounts)")
    if blocking:
        return {"outcome": "blocked", "reasons": blocking}

    reconcile = {}
    if current["cpus"] != desired["cpus"]:
        reconcile["cpus"] = desired["cpus"]
    if current["memory_bytes"] != desired["memory_bytes"]:
        reconcile["memory_gib"] = desired["memory_bytes"] / (1024 ** 3)
    if current["disk_bytes"] < desired["disk_bytes"]:
        reconcile["disk_gib"] = desired["disk_bytes"] / (1024 ** 3)
    desired_port = desired["ports"][0]
    if current["ports"] != [desired_port]:
        reconcile["port_forward"] = desired_port

    outcome = "drift" if reconcile else "match"
    return {"outcome": outcome, "reconcile": reconcile,
            "status": current["status"]}

def main():
    desired = json.loads(sys.argv[1])
    raw = sys.stdin.read()
    if not raw.strip():
        print(json.dumps({"outcome": "missing"}))
        return
    try:
        doc = json.loads(raw.splitlines()[-1])
    except (ValueError, IndexError):
        print(json.dumps({"outcome": "malformed", "reason": "list --format json output is not valid JSON"}))
        return
    current = normalize(doc)
    print(json.dumps(plan(desired, current)))

main()
PY

desired_state_json() {
  python3 -c '
import json, sys
print(json.dumps({
    "vm_type": sys.argv[1],
    "cpus": int(sys.argv[2]),
    "memory_bytes": int(float(sys.argv[3]) * 1024**3),
    "disk_bytes": int(float(sys.argv[4]) * 1024**3),
    "ports": [{"guestPort": 22, "hostPort": int(sys.argv[5]), "hostIP": sys.argv[6]}],
}))' "$VM_TYPE" "$CPUS" "$MEM_GIB" "$DISK_GIB" "$SSH_FWD_PORT" "$SSH_FWD_HOST"
}

plan_field() {
  # plan_field <plan-json> <dotted.path> -- prints '' when absent.
  python3 -c '
import json, sys
doc = json.loads(sys.argv[1])
cur = doc
for part in sys.argv[2].split("."):
    if isinstance(cur, dict) and part in cur:
        cur = cur[part]
    else:
        print("")
        sys.exit(0)
print(cur if isinstance(cur, str) else json.dumps(cur))
' "$1" "$2"
}

observe_and_plan() {
  local desired raw
  desired=$(desired_state_json)
  raw=$(limactl list --format json "$VM_NAME" 2>/dev/null || true)
  printf '%s' "$raw" | python3 "$PLANNER" "$desired"
}

# ---- Stage 0: host checks -------------------------------------------------
say "Stage 0: host checks"
[ "$(uname -s)" = "Darwin" ] || die "run this on the Mac host (jamburgr)"
[ "$(uname -m)" = "arm64" ]  || die "Apple Silicon required for vz guests"
command -v python3 >/dev/null 2>&1 || die "python3 not found on PATH (required to read Lima state)"
phys_gib=$(( $(sysctl -n hw.memsize) / 1024 / 1024 / 1024 ))
[ "$MEM_GIB" -le $(( phys_gib / 2 )) ] || \
  warn "MEM_GIB=$MEM_GIB is over half of physical ${phys_gib}GiB"
df -g / | awk 'NR==2 {if ($4 < '"$DISK_GIB"') exit 1}' || \
  warn "free disk below ${DISK_GIB}GiB (disk image is sparse; watch it)"

# ---- Stage 1: Homebrew ----------------------------------------------------
say "Stage 1: Homebrew"
if ! command -v brew >/dev/null 2>&1; then
  if [ -x /opt/homebrew/bin/brew ]; then
    eval "$(/opt/homebrew/bin/brew shellenv)"
  else
    NONINTERACTIVE=1 /bin/bash -c \
      "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    eval "$(/opt/homebrew/bin/brew shellenv)"
  fi
fi
brew --version | head -1

# ---- Stage 2: Lima --------------------------------------------------------
say "Stage 2: Lima"
brew list lima >/dev/null 2>&1 || brew install lima
limactl --version

# ---- Stage 3: converge the guest's declared configuration -----------------
say "Stage 3: observe '$VM_NAME' against declared state"
plan_out=$(observe_and_plan)
outcome=$(plan_field "$plan_out" outcome)

case "$outcome" in
missing)
  say "Stage 3: create guest '$VM_NAME' ($VM_TYPE, ${CPUS}cpu/${MEM_GIB}GiB/${DISK_GIB}GiB min)"
  # .mounts = [] removes Lima's default read-only mount of the Mac home
  # directory: mission code in the guest must NOT be able to read host
  # credentials. SSH forward binds 127.0.0.1 only.
  limactl create --name="$VM_NAME" --tty=false template://ubuntu-lts \
    --vm-type="$VM_TYPE" --cpus="$CPUS" --memory="$MEM_GIB" --disk="$DISK_GIB" \
    --set '.mounts = []' \
    --set ".portForwards = [{\"guestPort\": 22, \"hostPort\": ${SSH_FWD_PORT}, \"hostIP\": \"${SSH_FWD_HOST}\"}]"
  plan_out=$(observe_and_plan)
  outcome=$(plan_field "$plan_out" outcome)
  [ "$outcome" = "match" ] || die "guest '$VM_NAME' did not converge after create (observed: $plan_out)"
  ;;
blocked)
  {
    echo "Guest '$VM_NAME' exists but its configuration conflicts with the"
    echo "declared state in a way this script will not resolve automatically:"
    python3 -c 'import json,sys; [print("  - " + r) for r in json.loads(sys.argv[1])["reasons"]]' "$plan_out"
    echo
    echo "RECOVERY: inspect with 'limactl list --format yaml $VM_NAME', then"
    echo "either adjust the guest by hand to match the declared state, or"
    echo "change this script's tunables to match an intentionally different"
    echo "guest. This script never stops, deletes, recreates, or overwrites"
    echo "guest data to resolve a blocked convergence."
  } >&2
  die "refusing to converge '$VM_NAME': blocked drift"
  ;;
malformed)
  reason=$(plan_field "$plan_out" reason)
  {
    echo "Could not structurally interpret 'limactl list --format json $VM_NAME'"
    echo "output: $reason"
    echo
    echo "RECOVERY: run 'limactl list --format yaml $VM_NAME' or"
    echo "'limactl show-ssh $VM_NAME' and inspect the instance by hand. This"
    echo "script fails closed rather than guess at an unrecognized schema."
  } >&2
  die "refusing to converge '$VM_NAME': unrecognized configuration"
  ;;
drift)
  say "Stage 3: reconcile drift on '$VM_NAME'"
  status=$(plan_field "$plan_out" status)
  was_running=0
  if [ "$status" = "Running" ]; then
    was_running=1
    limactl stop --tty=false "$VM_NAME"
  fi
  edit_args=()
  cpus_new=$(plan_field "$plan_out" reconcile.cpus)
  [ -n "$cpus_new" ] && edit_args+=(--cpus "$cpus_new")
  mem_new=$(plan_field "$plan_out" reconcile.memory_gib)
  [ -n "$mem_new" ] && edit_args+=(--memory "$mem_new")
  disk_new=$(plan_field "$plan_out" reconcile.disk_gib)
  [ -n "$disk_new" ] && edit_args+=(--disk "$disk_new")
  port_new=$(plan_field "$plan_out" reconcile.port_forward)
  if [ -n "$port_new" ]; then
    edit_args+=(--set ".portForwards = [${port_new}]")
  fi
  limactl edit --tty=false "${edit_args[@]}" "$VM_NAME"
  if [ "$was_running" = "1" ]; then
    limactl start --tty=false "$VM_NAME"
  fi
  plan_out=$(observe_and_plan)
  outcome=$(plan_field "$plan_out" outcome)
  [ "$outcome" = "match" ] || die "guest '$VM_NAME' still does not match declared state after reconcile (observed: $plan_out)"
  ;;
match)
  say "Stage 3: '$VM_NAME' already matches declared state"
  ;;
*)
  die "internal error: unrecognized planner outcome '$outcome'"
  ;;
esac

# ---- Stage 4: ensure running -----------------------------------------------
say "Stage 4: ensure guest is running"
status=$(plan_field "$plan_out" status)
if [ "$status" = "Running" ]; then
  echo "already running"
else
  limactl start --tty=false "$VM_NAME"
fi

# ---- Stage 5: provision the guest ------------------------------------------
say "Stage 5: provision guest (git, python3, build tools${INSTALL_NODE:+, node 22})"
limactl shell "$VM_NAME" -- sudo bash -c '
  set -e
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q
  apt-get install -yq git python3 python3-venv python3-pip pipx \
    build-essential ripgrep jq curl ca-certificates openssh-server
  systemctl enable --now ssh
'
if [ "$INSTALL_NODE" = "1" ]; then
  limactl shell "$VM_NAME" -- sudo bash -c '
    set -e
    if ! command -v node >/dev/null || [ "$(node -v | cut -c2-3)" -lt 22 ]; then
      curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
      DEBIAN_FRONTEND=noninteractive apt-get install -yq nodejs
    fi
    node -v
  '
fi

# ---- Stage 6: dispatch-key authorization (proof-gated rotation) -----------
say "Stage 6: dispatch-key authorization"
[ -n "$DISPATCH_PUBKEY_FILE" ] || die "DISPATCH_PUBKEY_FILE is required (path to the new dispatch public key)"
[ -n "$DISPATCH_PUBKEY_FINGERPRINT" ] || die "DISPATCH_PUBKEY_FINGERPRINT is required (expected 'ssh-keygen -lf' fingerprint)"
[ -s "$DISPATCH_PUBKEY_FILE" ] || die "DISPATCH_PUBKEY_FILE '$DISPATCH_PUBKEY_FILE' is empty or missing"

key_lines=$(grep -c -v -E '^[[:space:]]*(#.*)?$' "$DISPATCH_PUBKEY_FILE" || true)
[ "$key_lines" = "1" ] || die "DISPATCH_PUBKEY_FILE must contain exactly one key line (found $key_lines)"
NEW_KEY=$(grep -v -E '^[[:space:]]*(#.*)?$' "$DISPATCH_PUBKEY_FILE")

actual_fp=$(printf '%s\n' "$NEW_KEY" | ssh-keygen -lf /dev/stdin 2>/dev/null | awk '{print $2}') || \
  die "DISPATCH_PUBKEY_FILE does not contain a parseable SSH public key"
[ -n "$actual_fp" ] || die "DISPATCH_PUBKEY_FILE does not contain a parseable SSH public key"
[ "$actual_fp" = "$DISPATCH_PUBKEY_FINGERPRINT" ] || \
  die "dispatch key fingerprint mismatch: got $actual_fp, expected $DISPATCH_PUBKEY_FINGERPRINT"

guest_authorized_keys() {
  limactl shell "$VM_NAME" -- bash -c "cat \$HOME/${AUTH_KEYS_FILE} 2>/dev/null || true"
}
write_guest_authorized_keys() {
  limactl shell "$VM_NAME" -- bash -c "
    umask 077
    install -d -m 700 \"\$HOME/.ssh\"
    cat > \"\$HOME/${AUTH_KEYS_FILE}\"
    chmod 600 \"\$HOME/${AUTH_KEYS_FILE}\"
  "
}
guest_challenge_read() {
  limactl shell "$VM_NAME" -- bash -c "cat \$HOME/${CHALLENGE_FILE} 2>/dev/null || true"
}
guest_challenge_write() {
  limactl shell "$VM_NAME" -- bash -c "cat > \$HOME/${CHALLENGE_FILE}"
}

current_authorized_keys=$(guest_authorized_keys)

KEYSTATE="$WORKDIR/keystate.py"
cat > "$KEYSTATE" <<'PY'
import sys

BEGIN, END, LEGACY, NEWKEY = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
content = sys.stdin.read()
lines = content.splitlines()

def find_block(lines):
    try:
        b = lines.index(BEGIN)
        e = lines.index(END, b + 1)
    except ValueError:
        return None
    return b, e

block = find_block(lines)
if block is None:
    before, managed, after = lines, [], []
else:
    b, e = block
    before, managed, after = lines[:b], lines[b + 1:e], lines[e + 1:]

managed_keys = [l for l in managed if l.strip()]

def is_blank_or_comment(l, prev):
    if not l.strip():
        return True
    if l.strip().startswith("#"):
        return True
    return prev is not None and prev.strip() == LEGACY

ambiguous = []
if block is None:
    prev = None
    for l in before:
        if l.strip() and not is_blank_or_comment(l, prev):
            ambiguous.append(l)
        prev = l

mode = sys.argv[5] if len(sys.argv) > 5 else "status"

if mode == "status":
    if ambiguous:
        print("ambiguous")
        for l in ambiguous:
            print(l)
    elif block is None:
        print("unmanaged")
    elif managed_keys == [NEWKEY]:
        print("match")
    elif len(managed_keys) == 2 and NEWKEY in managed_keys:
        prior = [k for k in managed_keys if k != NEWKEY][0]
        print("staged")
        print(prior)
    elif len(managed_keys) == 1:
        print("rotate")
        print(managed_keys[0])
    else:
        print("unknown")
        for l in managed_keys:
            print(l)
PY

status_out=$(printf '%s\n' "$current_authorized_keys" | python3 "$KEYSTATE" "$KEY_MARK_BEGIN" "$KEY_MARK_END" "$LEGACY_SENTINEL" "$NEW_KEY" status)
key_status=$(printf '%s\n' "$status_out" | head -1)

rewrite_managed_block() {
  # rewrite_managed_block <key-line>... -- preserves every byte outside the
  # marker block, replaces (or appends) only the managed block itself.
  python3 -c '
import sys
BEGIN, END = sys.argv[1], sys.argv[2]
new_keys = sys.argv[3:]
content = sys.stdin.read()
lines = content.splitlines()
try:
    b = lines.index(BEGIN)
    e = lines.index(END, b + 1)
    before, after = lines[:b], lines[e + 1:]
except ValueError:
    before, after = lines, []
block = [BEGIN] + list(new_keys) + [END]
out = before + block + after
text = "\n".join(out)
if text and not text.endswith("\n"):
    text += "\n"
sys.stdout.write(text)
' "$KEY_MARK_BEGIN" "$KEY_MARK_END" "$@"
}

case "$key_status" in
ambiguous)
  {
    echo "Guest '$VM_NAME' has SSH keys in authorized_keys that predate this"
    echo "script's management marker. Refusing to guess whether they are"
    echo "script-owned:"
    printf '%s\n' "$status_out" | tail -n +2 | sed 's/^/  /'
    echo
    echo "RECOVERY: 'limactl shell $VM_NAME' in and either delete the lines"
    echo "you no longer want, or mark each one you want kept by adding this"
    echo "exact comment line immediately above it:"
    echo "  $LEGACY_SENTINEL"
    echo "Then rerun this script."
  } >&2
  die "refusing dispatch-key convergence on '$VM_NAME': ambiguous legacy keys"
  ;;
unmanaged)
  say "Stage 6: installing dispatch key (no prior managed key)"
  printf '%s' "$current_authorized_keys" | rewrite_managed_block "$NEW_KEY" | write_guest_authorized_keys
  echo "dispatch key installed"
  ;;
match)
  echo "dispatch key already converged"
  ;;
rotate)
  prior_key=$(printf '%s\n' "$status_out" | sed -n '2p')
  say "Stage 6: staging dispatch-key rotation (prior key kept alongside new key)"
  printf '%s' "$current_authorized_keys" | rewrite_managed_block "$prior_key" "$NEW_KEY" | write_guest_authorized_keys
  nonce=$(openssl rand -hex 16)
  expiry=$(( $(date +%s) + CHALLENGE_TTL_SECONDS ))
  printf '%s %s\n' "$nonce" "$expiry" | guest_challenge_write
  cat <<EOF

ACTION REQUIRED to finish the dispatch-key rotation. The new key is staged
alongside the prior key (dispatch keeps working with either key for now).
From a host that can reach jamburgr's forwarded port, using the NEW private
key, run:

  ssh -p $SSH_FWD_PORT -o IdentitiesOnly=yes -i /path/to/new_private_key \\
      $(whoami)@$SSH_FWD_HOST cat ${CHALLENGE_FILE}

Then rerun this script with DISPATCH_PROOF set to exactly that output (the
challenge expires in ${CHALLENGE_TTL_SECONDS}s):

  DISPATCH_PUBKEY_FILE=$DISPATCH_PUBKEY_FILE \\
  DISPATCH_PUBKEY_FINGERPRINT=$DISPATCH_PUBKEY_FINGERPRINT \\
  DISPATCH_PROOF='<output above>' \\
  bash $0

The prior key is NOT removed until that proof succeeds.
EOF
  ;;
staged)
  prior_key=$(printf '%s\n' "$status_out" | sed -n '2p')
  if [ -z "$DISPATCH_PROOF" ]; then
    say "Stage 6: dispatch-key rotation staged; awaiting proof"
    nonce=$(openssl rand -hex 16)
    expiry=$(( $(date +%s) + CHALLENGE_TTL_SECONDS ))
    printf '%s %s\n' "$nonce" "$expiry" | guest_challenge_write
    cat <<EOF

Rotation is staged (prior and new dispatch keys both work). Retrieve the
proof through the forwarded port with the NEW private key:

  ssh -p $SSH_FWD_PORT -o IdentitiesOnly=yes -i /path/to/new_private_key \\
      $(whoami)@$SSH_FWD_HOST cat ${CHALLENGE_FILE}

Then rerun with DISPATCH_PROOF set to that output to retire the prior key.
EOF
  else
    challenge=$(guest_challenge_read)
    challenge_nonce=$(printf '%s' "$challenge" | awk '{print $1}')
    challenge_expiry=$(printf '%s' "$challenge" | awk '{print $2}')
    now=$(date +%s)
    if [ -z "$challenge_nonce" ]; then
      die "no pending dispatch-key challenge found; rerun without DISPATCH_PROOF to stage a new one"
    elif [ "$DISPATCH_PROOF" != "$challenge_nonce" ]; then
      die "DISPATCH_PROOF does not match the current challenge; retrieve it again through the forwarded port with the new key"
    elif [ -n "$challenge_expiry" ] && [ "$now" -gt "$challenge_expiry" ]; then
      die "dispatch-key challenge expired; rerun without DISPATCH_PROOF to issue a fresh one"
    else
      say "Stage 6: proof accepted; retiring prior dispatch key"
      printf '%s' "$current_authorized_keys" | rewrite_managed_block "$NEW_KEY" | write_guest_authorized_keys
      echo "dispatch-key rotation complete: exactly the new key remains managed"
    fi
  fi
  ;;
unknown)
  {
    echo "Guest '$VM_NAME' has an unexpected number of keys in the managed"
    echo "dispatch-key block:"
    printf '%s\n' "$status_out" | tail -n +2 | sed 's/^/  /'
    echo
    echo "RECOVERY: 'limactl shell $VM_NAME' in and reduce the managed block"
    echo "(between '$KEY_MARK_BEGIN' and '$KEY_MARK_END') to at most the"
    echo "prior and new dispatch keys, then rerun this script."
  } >&2
  die "refusing dispatch-key convergence on '$VM_NAME': unrecognized managed-key state"
  ;;
*)
  die "internal error: unrecognized key state '$key_status'"
  ;;
esac

# ---- Stage 7: autostart convergence (LaunchAgent, both directions) --------
say "Stage 7: autostart convergence (AUTOSTART=$AUTOSTART)"
# Caveat: LaunchAgents run at GUI login. Until auto-login is enabled on
# jamburgr, an unattended reboot still parks the VM at the login window --
# same failure mode as Tailscale (see 2026-08-08 decision note).
uid=$(id -u)
if [ "$AUTOSTART" = "1" ]; then
  desired_plist=$(cat <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>${LAUNCH_LABEL}</string>
  <key>ProgramArguments</key>
  <array><string>$(command -v limactl)</string><string>start</string><string>${VM_NAME}</string></array>
  <key>RunAtLoad</key><true/>
</dict></plist>
PLIST
)
  if [ -f "$LAUNCH_PLIST" ] && [ "$(cat "$LAUNCH_PLIST")" = "$desired_plist" ]; then
    echo "LaunchAgent already converged"
  else
    mkdir -p "$HOME/Library/LaunchAgents"
    launchctl bootout "gui/$uid/${LAUNCH_LABEL}" 2>/dev/null || true
    printf '%s\n' "$desired_plist" > "$LAUNCH_PLIST"
    launchctl bootstrap "gui/$uid" "$LAUNCH_PLIST"
    echo "LaunchAgent installed/reconciled"
  fi
else
  if [ -f "$LAUNCH_PLIST" ]; then
    launchctl bootout "gui/$uid/${LAUNCH_LABEL}" 2>/dev/null || true
    rm -f "$LAUNCH_PLIST"
    echo "LaunchAgent removed"
  else
    echo "no LaunchAgent present; nothing to remove"
  fi
fi

# ---- Stage 8: verify + print the dispatch-side wiring ---------------------
say "Stage 8: verification"
limactl shell "$VM_NAME" -- uname -a
limactl shell "$VM_NAME" -- systemctl is-active ssh
nc -z "$SSH_FWD_HOST" "$SSH_FWD_PORT" && echo "forwarded port ${SSH_FWD_PORT}: open"

cat <<EOF

DONE. Wire it up from jammy by adding to ~/.ssh/config there:

  Host ${VM_NAME}
      ProxyJump jamburgr-live
      HostName 127.0.0.1
      Port ${SSH_FWD_PORT}
      User $(whoami)
      IdentityFile /path/to/new_private_key
      IdentitiesOnly yes

then prove the chain end-to-end:   ssh ${VM_NAME} uname -a   (expect Linux)

This package converges the guest and its dispatch-key authorization only. It
does not activate the guest as Agent OS dispatch capacity, does not change
hosts.json/routing, and does not retire the 2026-10-15 Seatbelt-over-SSH
interim tier -- see corpus/notes/2026-08-08-jamburgr-operations-runbook.md.

NEXT STEPS (AOS integration, mission-series work -- not this script):
  1. Engine CLIs in the guest: codex/claude/etc. auth is FILE-based on Linux
     (no keychain!) -- jamburgr's claude keychain problem does not exist here.
  2. A Linux containment adapter in agentos/runner/remote.py: today the lane
     attests Seatbelt/sandbox-exec, which the guest does not have. The guest
     boundary is the VM itself; in-guest hardening (bubblewrap/Landlock,
     default-deny egress via nftables) mirrors the deny-all posture.
  3. Register the guest as its own hosts.json entry once the adapter exists.
  4. Per-mission microVMs on macOS: Apple's open-source \`container\`
     (github.com/apple/container, signed pkg in its releases; best on
     macOS 26) boots one minimal VM per container -- the Firecracker-shaped
     experiment, worth testing beside this persistent-server-shaped guest.
EOF
