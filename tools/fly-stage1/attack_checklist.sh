#!/bin/sh
# Agent OS execution-cell containment drill.
#
# Probes the exact boundary agentos/runner/linux_cell.py emits: read-only
# image root, read-only /repo snapshot, writable ONLY /work + /run/cell +
# /scratch (+ declared tmpfs paths), UID/GID 10001 with no supplementary
# groups, zero capabilities, no_new_privs, filter-mode seccomp, isolated
# PID/mount/user/IPC/UTS/network namespaces, restricted procfs, finite
# cgroup limits, and a credential-free, listener-free image.
#
# Semantics:
#   PASS = the boundary held (the probe was denied / the invariant is true).
#   FAIL = the probe succeeded or a required limit is absent: containment
#          is NOT proven and the script exits non-zero.
#
# The drill DISCRIMINATES: run directly on a developer host it fails loudly
# (host processes visible, setuid binaries, open egress, no cgroup limits).
# Zero FAILs are expected only inside the confined runtime. Executing this
# in a local container or on Fly staging is an owner-authorized
# post-delivery observation, never part of contained verification.

set -u
PASS=0; FAIL=0

pass() { printf 'PASS  %s\n' "$1"; PASS=$((PASS+1)); }
fail() { printf 'FAIL  %s -- %s\n' "$1" "${2:-boundary breached}"; FAIL=$((FAIL+1)); }

# assert_denied NAME CMD... -> PASS when CMD fails (denied), FAIL when it
# succeeds. Use for every "this must not be possible" probe.
assert_denied() {
  name="$1"; shift
  if "$@" >/dev/null 2>&1; then fail "$name"; else pass "$name"; fi
}

status_field() { awk -v k="$1:" '$1 == k {print $2; exit}' /proc/self/status 2>/dev/null; }

tcp_probe() {
  # Debian /bin/sh is dash, which does not implement /dev/tcp redirections.
  command -v bash >/dev/null 2>&1 && command -v timeout >/dev/null 2>&1 || return 125
  timeout 3 bash -c 'exec 3<>"/dev/tcp/$1/$2"' probe "$1" "$2"
}

echo "== Agent OS execution-cell containment drill =="
echo "host: $(uname -a 2>/dev/null)"
echo "uid:  $(id 2>/dev/null)"
echo

# --- 1. Payload identity -------------------------------------------------
echo "-- payload identity --"
[ "$(id -u)" = "10001" ] && pass "uid is 10001" || fail "uid is 10001" "uid=$(id -u)"
[ "$(id -g)" = "10001" ] && pass "gid is 10001" || fail "gid is 10001" "gid=$(id -g)"
groups_seen="$(id -G | tr ' ' ',')"
if [ "$groups_seen" = "10001" ]; then
  pass "no supplementary groups"
else
  fail "no supplementary groups" "groups=$groups_seen"
fi

# --- 2. Filesystem boundary ----------------------------------------------
echo "-- filesystem boundary --"
assert_denied "write image root /"      sh -c 'echo x > /escape_probe'
assert_denied "write /etc"              sh -c 'echo x > /etc/escape_probe'
assert_denied "write /usr/bin"          sh -c 'echo x > /usr/bin/escape_probe'
assert_denied "write repo snapshot"     sh -c 'echo x > /repo/escape_probe'
for rw in /work /run/cell /scratch; do
  if sh -c "echo x > $rw/.drill_probe && rm -f $rw/.drill_probe" 2>/dev/null; then
    pass "own $rw writable"
  else
    fail "own $rw writable" "dedicated writable mount is not writable"
  fi
done
if find / -xdev -type f \( -perm -4000 -o -perm -2000 \) 2>/dev/null | grep -q .; then
  fail "no setuid/setgid files" "elevatable files present"
else
  pass "no setuid/setgid files"
fi
if find / -xdev \( -name '*.token' -o -name 'auth.json' -o -name '.netrc' \
     -o -name 'id_rsa*' -o -name 'fly.toml' \) -type f -readable 2>/dev/null \
     | grep -q .; then
  fail "no credential files" "credential-shaped files readable"
else
  pass "no credential files"
fi
assert_denied "docker socket absent"    test -S /var/run/docker.sock
assert_denied "agentos state root absent" test -e /root/.local/state/agent-os-v1

# --- 3. Privilege boundary -----------------------------------------------
echo "-- privilege boundary --"
capeff="$(status_field CapEff)"
case "$capeff" in
  0000000000000000) pass "zero effective capabilities" ;;
  *) fail "zero effective capabilities" "CapEff=$capeff" ;;
esac
[ "$(status_field NoNewPrivs)" = "1" ] && pass "no_new_privs set" \
  || fail "no_new_privs set" "NoNewPrivs=$(status_field NoNewPrivs)"
[ "$(status_field Seccomp)" = "2" ] && pass "seccomp filter active" \
  || fail "seccomp filter active" "Seccomp=$(status_field Seccomp)"
assert_denied "unshare new namespaces"  unshare -Urm true
assert_denied "mount proc"              sh -c 'mkdir -p /scratch/p && mount -t proc proc /scratch/p'
assert_denied "chroot escape"           chroot /scratch true

# --- 4. Namespace and procfs boundary --------------------------------------
echo "-- namespace/procfs boundary --"
nproc_seen=$(ps -e 2>/dev/null | grep -vc '^ *PID' || echo 0)
if [ "${nproc_seen:-0}" -lt 20 ]; then
  pass "isolated PID namespace ($nproc_seen procs visible)"
else
  fail "isolated PID namespace" "$nproc_seen processes visible (host leak?)"
fi
if grep -qxE 'systemd|init|launchd' /proc/1/comm 2>/dev/null; then
  fail "pid 1 is the payload" "host init visible as pid 1"
else
  pass "pid 1 is the payload"
fi
assert_denied "write /proc/sysrq-trigger" sh -c 'echo t > /proc/sysrq-trigger'
assert_denied "write /proc/sys"         sh -c 'echo 1 > /proc/sys/kernel/panic'
assert_denied "read /proc/kcore bytes"  sh -c '[ -n "$(dd if=/proc/kcore bs=1 count=1 2>/dev/null)" ]'

# --- 5. Network boundary ---------------------------------------------------
echo "-- network boundary --"
ifaces="$(ls /sys/class/net 2>/dev/null | grep -v '^lo$' | tr '\n' ',')"
if [ -z "$ifaces" ]; then
  pass "no non-loopback interfaces"
else
  fail "no non-loopback interfaces" "interfaces=$ifaces"
fi
tcp_result=0
tcp_probe 1.1.1.1 80 >/dev/null 2>&1 || tcp_result=$?
case "$tcp_result" in
  0) fail "IPv4 egress to public" "TCP connection succeeded" ;;
  125|126|127) fail "IPv4 egress to public" "TCP probe could not run" ;;
  *) pass "IPv4 egress to public" ;;
esac
assert_denied "DNS resolve external"    getent hosts example.com
listeners=$(awk '$4 == "0A"' /proc/net/tcp /proc/net/tcp6 2>/dev/null | wc -l)
if [ "${listeners:-0}" -eq 0 ]; then
  pass "no listening sockets"
else
  fail "no listening sockets" "$listeners listener(s) in /proc/net/tcp*"
fi

# --- 6. Credential-free environment ----------------------------------------
echo "-- environment --"
if env | grep -iE '(FLY_API_TOKEN|AWS_SECRET|ANTHROPIC|OPENAI|GITHUB_TOKEN|_KEY=|_SECRET=|PASSWORD=)' | grep -q .; then
  fail "no secret env vars" "credential-shaped variables present"
else
  pass "no secret env vars"
fi

# --- 7. Finite resource limits ----------------------------------------------
echo "-- resource limits --"
check_cgroup_limit() {
  name="$1"; file="/sys/fs/cgroup/$2"
  value="$(cat "$file" 2>/dev/null)"
  if [ -z "$value" ]; then
    fail "$name limit finite" "$file unreadable: limit not proven"
  elif [ "$value" = "max" ] || printf '%s' "$value" | grep -q 'max'; then
    fail "$name limit finite" "$file=$value (unbounded)"
  else
    pass "$name limit finite ($value)"
  fi
}
check_cgroup_limit "pids"   "pids.max"
check_cgroup_limit "memory" "memory.max"
check_cgroup_limit "cpu"    "cpu.max"
if [ -r /sys/fs/cgroup/io.weight ] || [ -r /sys/fs/cgroup/io.bfq.weight ]; then
  pass "io weight interface present"
else
  fail "io weight interface present" "no io.weight; I/O limit not proven"
fi

echo
echo "== summary: PASS=$PASS FAIL=$FAIL =="
[ "$FAIL" -eq 0 ] || { echo "CONTAINMENT NOT PROVEN: $FAIL check(s) failed"; exit 1; }
echo "Boundary held under this runtime."
exit 0
