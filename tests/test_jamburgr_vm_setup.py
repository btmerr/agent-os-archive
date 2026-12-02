"""Hermetic subprocess tests for tools/setup-jamburgr-linux-vm.sh.

The real script talks to `limactl`, `launchctl`, `brew`, and `nc` on jamburgr,
and to a Linux guest over `limactl shell`. Every test here runs the actual
shell script as a subprocess against a stubbed PATH: a Python stand-in for
`limactl` that keeps guest state in a small JSON "world" file (covering the
create/list/edit/stop/start/shell surface the script actually calls, across
Lima's top-level-vs-nested-config and IEC-string-vs-raw-bytes schema
variants), plus minimal stubs for `launchctl`/`brew`/`nc`. `limactl shell`
re-execs the given command with HOME pointed at a fake per-guest home
directory, so the script's own `cat`/`install`/`chmod` calls do real,
observable file I/O against that fake guest filesystem -- no real Lima,
network, or host mutation is ever touched. SSH key material is generated
with the real `ssh-keygen`, a pure local computation, so fingerprint
validation is exercised faithfully rather than reimplemented.
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "setup-jamburgr-linux-vm.sh"

LIMACTL_STUB = r'''#!/usr/bin/env python3
import json, os, sys

WORLD = os.environ["LIMA_WORLD"]
LOG = os.environ.get("FAKE_LOG")


def load():
    if os.path.exists(WORLD):
        with open(WORLD) as f:
            return json.load(f)
    return {"instances": {}}


def save(world):
    with open(WORLD, "w") as f:
        json.dump(world, f)


def log(argv):
    if LOG:
        with open(LOG, "a") as f:
            f.write(json.dumps({"bin": "limactl", "argv": argv}) + "\n")


def parse(argv, value_flags):
    values, sets, positionals = {}, [], []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--set":
            sets.append(argv[i + 1])
            i += 2
            continue
        matched = False
        for flag in value_flags:
            if a == flag:
                values[flag] = argv[i + 1]
                i += 2
                matched = True
                break
            if a.startswith(flag + "="):
                values[flag] = a[len(flag) + 1:]
                i += 1
                matched = True
                break
        if matched:
            continue
        if a.startswith("-"):
            i += 1
            continue
        positionals.append(a)
        i += 1
    return values, sets, positionals


def apply_sets(config, sets):
    for s in sets:
        lhs, _, rhs = s.partition("=")
        lhs, rhs = lhs.strip(), rhs.strip()
        if lhs == ".mounts":
            config["mounts"] = json.loads(rhs)
        elif lhs == ".portForwards":
            config["portForwards"] = json.loads(rhs)


def guest_home(name):
    return os.path.join(os.path.dirname(WORLD), "guest-homes", name)


def main():
    argv = sys.argv[1:]
    log(argv)
    if not argv:
        sys.exit(1)
    cmd, rest = argv[0], argv[1:]

    if cmd == "--version":
        print("limactl version stub-1.0.0")
        return

    if cmd == "list":
        values, _, positionals = parse(rest, ["--format"])
        world = load()
        name = positionals[0] if positionals else None
        if name is None:
            for inst in world["instances"].values():
                print(json.dumps(inst["list_json"]))
            return
        inst = world["instances"].get(name)
        if inst is None:
            print('level=fatal msg="unmatched instances"', file=sys.stderr)
            sys.exit(1)
        print(json.dumps(inst["list_json"]))
        return

    if cmd == "create":
        values, sets, _ = parse(
            rest, ["--name", "--vm-type", "--cpus", "--memory", "--disk"])
        name = values["--name"]
        config = {"mounts": [], "portForwards": []}
        apply_sets(config, sets)
        world = load()
        world["instances"][name] = {"list_json": {
            "name": name, "status": "Stopped",
            "vmType": values.get("--vm-type"),
            "cpus": int(values["--cpus"]),
            "memory": values["--memory"] + "GiB",
            "disk": values["--disk"] + "GiB",
            "config": config,
        }}
        save(world)
        os.makedirs(os.path.join(guest_home(name), ".ssh"), exist_ok=True)
        return

    if cmd == "edit":
        values, sets, positionals = parse(
            rest, ["--cpus", "--memory", "--disk"])
        name = positionals[-1]
        world = load()
        inst = world["instances"][name]["list_json"]
        if "--cpus" in values:
            inst["cpus"] = int(values["--cpus"])
        if "--memory" in values:
            inst["memory"] = values["--memory"] + "GiB"
        if "--disk" in values:
            inst["disk"] = values["--disk"] + "GiB"
        apply_sets(inst.setdefault("config", {}), sets)
        save(world)
        return

    if cmd in ("stop", "start"):
        _, _, positionals = parse(rest, [])
        name = positionals[-1]
        world = load()
        world["instances"][name]["list_json"]["status"] = (
            "Stopped" if cmd == "stop" else "Running")
        save(world)
        return

    if cmd == "shell":
        i = 0
        while i < len(rest) and rest[i].startswith("-"):
            i += 1
        name = rest[i]
        i += 1
        if i < len(rest) and rest[i] == "--":
            i += 1
        command = rest[i:]
        home = guest_home(name)
        os.makedirs(home, exist_ok=True)
        env = dict(os.environ)
        env["HOME"] = home
        env["PATH"] = env["FAKE_GUEST_BIN"] + ":" + env["PATH"]
        os.execvpe(command[0], command, env)

    sys.exit(1)


main()
'''

LAUNCHCTL_STUB = r'''#!/usr/bin/env python3
import json, os, sys
log = os.environ.get("FAKE_LOG")
if log:
    with open(log, "a") as f:
        f.write(json.dumps({"bin": "launchctl", "argv": sys.argv[1:]}) + "\n")
sys.exit(0)
'''

BREW_STUB = r'''#!/usr/bin/env python3
import json, os, sys
log = os.environ.get("FAKE_LOG")
if log:
    with open(log, "a") as f:
        f.write(json.dumps({"bin": "brew", "argv": sys.argv[1:]}) + "\n")
argv = sys.argv[1:]
if argv[:1] == ["--version"]:
    print("Homebrew stub 1.0")
sys.exit(0)
'''

NC_STUB = r'''#!/usr/bin/env python3
import json, os, sys
log = os.environ.get("FAKE_LOG")
if log:
    with open(log, "a") as f:
        f.write(json.dumps({"bin": "nc", "argv": sys.argv[1:]}) + "\n")
sys.exit(0)
'''

# Stage 0 checks the host with `uname` and `sysctl`. Report the Apple
# Silicon Mac the script expects, so the tests run the same on Linux.
UNAME_STUB = r'''#!/bin/sh
case "$1" in
  -s) echo Darwin ;;
  -m) echo arm64 ;;
  *) exec /usr/bin/uname "$@" ;;
esac
'''
SYSCTL_STUB = r'''#!/bin/sh
if [ "$1" = -n ] && [ "$2" = hw.memsize ]; then echo 68719476736; exit 0; fi
echo "sysctl stub: unsupported $*" >&2
exit 1
'''

SUDO_STUB = "#!/bin/sh\nexec \"$@\"\n"
APT_GET_STUB = "#!/bin/sh\nexit 0\n"
SYSTEMCTL_STUB = "#!/bin/sh\nif [ \"$1\" = is-active ]; then echo active; fi\nexit 0\n"
NODE_STUB = "#!/bin/sh\nif [ \"$1\" = -v ]; then echo v22.0.0; fi\nexit 0\n"

DEFAULT_PORT_FORWARD = {"guestPort": 22, "hostPort": 2222, "hostIP": "127.0.0.1"}


def matching_instance(**overrides):
    inst = {
        "name": "agentvm", "status": "Running", "vmType": "vz", "cpus": 4,
        "memory": "8GiB", "disk": "60GiB",
        "config": {"mounts": [], "portForwards": [dict(DEFAULT_PORT_FORWARD)]},
    }
    inst.update(overrides)
    return inst


class JamburgrVmSetupTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.guest_bin = self.root / "guest-bin"
        self.guest_bin.mkdir()
        self.keys_dir = self.root / "keys"
        self.keys_dir.mkdir()
        self.world = self.root / "world.json"
        self.log = self.root / "commands.log"
        self._write_world({"instances": {}})
        self._fake(self.bin / "limactl", LIMACTL_STUB)
        self._fake(self.bin / "launchctl", LAUNCHCTL_STUB)
        self._fake(self.bin / "brew", BREW_STUB)
        self._fake(self.bin / "nc", NC_STUB)
        self._fake(self.bin / "uname", UNAME_STUB)
        self._fake(self.bin / "sysctl", SYSCTL_STUB)
        self._fake(self.guest_bin / "sudo", SUDO_STUB)
        self._fake(self.guest_bin / "apt-get", APT_GET_STUB)
        self._fake(self.guest_bin / "systemctl", SYSTEMCTL_STUB)
        self._fake(self.guest_bin / "node", NODE_STUB)
        self.dispatch_key, self.dispatch_fingerprint = self._generate_key("new")
        self.prior_key, self.prior_fingerprint = self._generate_key("prior")

    def tearDown(self):
        self.temp.cleanup()

    # -- fixture helpers -----------------------------------------------

    def _fake(self, path, body):
        path.write_text(body)
        path.chmod(0o755)

    def _generate_key(self, label):
        priv = self.keys_dir / label
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", label, "-f", str(priv)],
            check=True, capture_output=True)
        pub = (priv.with_suffix(".pub")).read_text().strip()
        fp = subprocess.run(
            ["ssh-keygen", "-lf", str(priv) + ".pub"],
            check=True, capture_output=True, text=True,
        ).stdout.split()[1]
        return pub, fp

    def _write_world(self, world):
        self.world.write_text(json.dumps(world))

    def _read_world(self):
        return json.loads(self.world.read_text())

    def _set_instance(self, **overrides):
        world = self._read_world()
        world["instances"]["agentvm"] = {"list_json": matching_instance(**overrides)}
        self._write_world(world)

    def _key_file(self, name, content):
        path = self.keys_dir / name
        path.write_text(content)
        return path

    def guest_home(self, name="agentvm"):
        return self.root / "guest-homes" / name

    def guest_authorized_keys(self, name="agentvm"):
        path = self.guest_home(name) / ".ssh" / "authorized_keys"
        return path.read_text() if path.exists() else None

    def write_guest_authorized_keys(self, content, name="agentvm"):
        ssh_dir = self.guest_home(name) / ".ssh"
        ssh_dir.mkdir(parents=True, exist_ok=True)
        (ssh_dir / "authorized_keys").write_text(content)

    def guest_challenge(self, name="agentvm"):
        path = self.guest_home(name) / ".agentos-dispatch-challenge"
        return path.read_text() if path.exists() else None

    def _env(self, **overrides):
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "LIMA_WORLD": str(self.world),
            "FAKE_LOG": str(self.log),
            "FAKE_GUEST_BIN": str(self.guest_bin),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            "AUTOSTART": "0",
            "DISPATCH_PUBKEY_FILE": str(self._key_file("default.pub", self.dispatch_key + "\n")),
            "DISPATCH_PUBKEY_FINGERPRINT": self.dispatch_fingerprint,
        }
        env.update({k: str(v) for k, v in overrides.items()})
        return env

    def run_setup(self, **env_overrides):
        return subprocess.run(
            [str(SCRIPT)], env=self._env(**env_overrides),
            capture_output=True, text=True)

    def calls(self, bin_name):
        if not self.log.exists():
            return []
        out = []
        for line in self.log.read_text().splitlines():
            entry = json.loads(line)
            if entry["bin"] == bin_name:
                out.append(entry["argv"])
        return out

    def limactl_subcommands(self):
        return [argv[0] if argv else None for argv in self.calls("limactl")]


class GuestConvergenceTests(JamburgrVmSetupTestCase):
    def test_missing_guest_is_created_with_declared_state(self):
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        world = self._read_world()
        inst = world["instances"]["agentvm"]["list_json"]
        self.assertEqual(inst["vmType"], "vz")
        self.assertEqual(inst["cpus"], 4)
        self.assertEqual(inst["memory"], "8GiB")
        self.assertEqual(inst["disk"], "60GiB")
        self.assertEqual(inst["config"]["mounts"], [])
        self.assertEqual(inst["config"]["portForwards"], [DEFAULT_PORT_FORWARD])
        self.assertIn("create", self.limactl_subcommands())

    def test_exact_match_performs_no_create_edit_stop_or_start(self):
        self._set_instance()
        self.write_guest_authorized_keys(
            f"# BEGIN agentos-dispatch-key (managed by setup-jamburgr-linux-vm.sh -- do not hand-edit this block)\n"
            f"{self.dispatch_key}\n"
            f"# END agentos-dispatch-key\n")
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        subs = self.limactl_subcommands()
        self.assertNotIn("create", subs)
        self.assertNotIn("edit", subs)
        self.assertNotIn("stop", subs)
        self.assertEqual(self.calls("launchctl"), [])

    def test_schema_variant_top_level_bytes_still_recognized_as_match(self):
        world = self._read_world()
        world["instances"]["agentvm"] = {"list_json": {
            "name": "agentvm", "status": "Running", "vmType": "vz", "cpus": 4,
            "memory": 8 * 1024 ** 3, "disk": 60 * 1024 ** 3,
            "mounts": [], "portForwards": [dict(DEFAULT_PORT_FORWARD)],
        }}
        self._write_world(world)
        self.write_guest_authorized_keys(
            "# BEGIN agentos-dispatch-key (managed by setup-jamburgr-linux-vm.sh -- do not hand-edit this block)\n"
            f"{self.dispatch_key}\n"
            "# END agentos-dispatch-key\n")
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("edit", self.limactl_subcommands())

    def test_wrong_vm_type_refuses_without_mutation(self):
        self._set_instance(vmType="qemu")
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("vm_type", result.stderr)
        subs = self.limactl_subcommands()
        self.assertNotIn("create", subs)
        self.assertNotIn("edit", subs)
        self.assertNotIn("stop", subs)
        self.assertNotIn("start", subs)

    def test_unexpected_mounts_refuse_without_removal(self):
        self._set_instance(config={
            "mounts": [{"location": "/Users/btmerr", "writable": False}],
            "portForwards": [dict(DEFAULT_PORT_FORWARD)],
        })
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mounts", result.stderr)
        subs = self.limactl_subcommands()
        self.assertNotIn("create", subs)
        self.assertNotIn("edit", subs)

    def test_cpu_memory_disk_port_drift_reconciles_through_edit(self):
        self._set_instance(
            status="Running", cpus=2, memory="4GiB", disk="30GiB",
            config={"mounts": [], "portForwards": [
                {"guestPort": 22, "hostPort": 9999, "hostIP": "127.0.0.1"}]})
        self.write_guest_authorized_keys(
            "# BEGIN agentos-dispatch-key (managed by setup-jamburgr-linux-vm.sh -- do not hand-edit this block)\n"
            f"{self.dispatch_key}\n"
            "# END agentos-dispatch-key\n")
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        subs = self.limactl_subcommands()
        self.assertIn("stop", subs)
        self.assertIn("edit", subs)
        self.assertIn("start", subs)
        self.assertNotIn("create", subs)
        edit_argv = self.calls("limactl")[subs.index("edit")]
        self.assertIn("--cpus", edit_argv)
        self.assertIn("--memory", edit_argv)
        self.assertIn("--disk", edit_argv)
        world = self._read_world()
        inst = world["instances"]["agentvm"]["list_json"]
        self.assertEqual(inst["cpus"], 4)
        self.assertEqual(inst["config"]["portForwards"], [DEFAULT_PORT_FORWARD])

    def test_larger_existing_disk_satisfies_minimum_and_is_never_shrunk(self):
        self._set_instance(disk="120GiB")
        self.write_guest_authorized_keys(
            "# BEGIN agentos-dispatch-key (managed by setup-jamburgr-linux-vm.sh -- do not hand-edit this block)\n"
            f"{self.dispatch_key}\n"
            "# END agentos-dispatch-key\n")
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        for argv in self.calls("limactl"):
            self.assertNotIn("--disk", argv)
        world = self._read_world()
        self.assertEqual(world["instances"]["agentvm"]["list_json"]["disk"], "120GiB")

    def test_malformed_current_state_fails_closed_without_mutation(self):
        world = self._read_world()
        world["instances"]["agentvm"] = {"list_json": {
            "name": "agentvm", "status": "Running", "vmType": "vz",
            "memory": "8GiB", "disk": "60GiB",
            "config": {"mounts": [], "portForwards": []},
        }}
        self._write_world(world)
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unrecognized configuration", result.stderr)
        subs = self.limactl_subcommands()
        self.assertNotIn("create", subs)
        self.assertNotIn("edit", subs)

    def test_no_destructive_action_across_all_blocking_failures(self):
        for kwargs in (
            {"vmType": "qemu"},
            {"config": {"mounts": [{"location": "/x", "writable": False}],
                        "portForwards": [dict(DEFAULT_PORT_FORWARD)]}},
        ):
            with self.subTest(kwargs=kwargs):
                self.log.unlink(missing_ok=True)
                self._set_instance(**kwargs)
                result = self.run_setup()
                self.assertNotEqual(result.returncode, 0)
                for argv in self.calls("limactl"):
                    self.assertNotIn(argv[0] if argv else None, ("delete", "stop"))


class AutostartConvergenceTests(JamburgrVmSetupTestCase):
    def _plist_path(self):
        return self.home / "Library" / "LaunchAgents" / "org.lima.agentvm.plist"

    def _expected_plist(self):
        limactl_path = str(self.bin / "limactl")
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            '  <key>Label</key><string>org.lima.agentvm</string>\n'
            '  <key>ProgramArguments</key>\n'
            f'  <array><string>{limactl_path}</string><string>start</string><string>agentvm</string></array>\n'
            '  <key>RunAtLoad</key><true/>\n'
            '</dict></plist>\n'
        )

    def _authorize_default_key(self):
        self.write_guest_authorized_keys(
            "# BEGIN agentos-dispatch-key (managed by setup-jamburgr-linux-vm.sh -- do not hand-edit this block)\n"
            f"{self.dispatch_key}\n"
            "# END agentos-dispatch-key\n")

    def test_autostart_1_installs_launch_agent(self):
        self._set_instance()
        self._authorize_default_key()
        result = self.run_setup(AUTOSTART=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self._plist_path().exists())
        self.assertEqual(self._plist_path().read_text(), self._expected_plist())
        bootstrap_calls = [a for a in self.calls("launchctl") if a and a[0] == "bootstrap"]
        self.assertEqual(len(bootstrap_calls), 1)

    def test_autostart_1_rerun_with_converged_plist_is_a_no_op(self):
        self._set_instance()
        self._authorize_default_key()
        (self.home / "Library" / "LaunchAgents").mkdir(parents=True)
        self._plist_path().write_text(self._expected_plist())
        result = self.run_setup(AUTOSTART=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls("launchctl"), [])

    def test_autostart_0_after_1_unloads_and_removes_launch_agent(self):
        self._set_instance()
        self._authorize_default_key()
        (self.home / "Library" / "LaunchAgents").mkdir(parents=True)
        self._plist_path().write_text(self._expected_plist())
        result = self.run_setup(AUTOSTART=0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self._plist_path().exists())
        bootout_calls = [a for a in self.calls("launchctl") if a and a[0] == "bootout"]
        self.assertEqual(len(bootout_calls), 1)

    def test_autostart_0_leaves_unrelated_launch_agents_untouched(self):
        self._set_instance()
        self._authorize_default_key()
        launch_agents = self.home / "Library" / "LaunchAgents"
        launch_agents.mkdir(parents=True)
        other = launch_agents / "com.example.other.plist"
        other.write_text("unrelated plist content\n")
        result = self.run_setup(AUTOSTART=0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(other.read_text(), "unrelated plist content\n")
        for argv in self.calls("launchctl"):
            self.assertNotIn("com.example.other", " ".join(argv))


class DispatchKeyRotationTests(JamburgrVmSetupTestCase):
    def setUp(self):
        super().setUp()
        self._set_instance()

    def _marker_block(self, *keys):
        lines = ["# BEGIN agentos-dispatch-key (managed by setup-jamburgr-linux-vm.sh -- do not hand-edit this block)"]
        lines.extend(keys)
        lines.append("# END agentos-dispatch-key")
        return "\n".join(lines) + "\n"

    def test_fresh_guest_installs_single_key_directly(self):
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        content = self.guest_authorized_keys()
        self.assertEqual(content, self._marker_block(self.dispatch_key))

    def test_already_matching_key_is_a_no_op(self):
        self.write_guest_authorized_keys(self._marker_block(self.dispatch_key))
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already converged", result.stdout)
        self.assertEqual(self.guest_authorized_keys(), self._marker_block(self.dispatch_key))

    def test_rotation_stages_prior_and_new_key_and_prints_proof_command(self):
        self.write_guest_authorized_keys(self._marker_block(self.prior_key))
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ACTION REQUIRED", result.stdout)
        content = self.guest_authorized_keys()
        self.assertIn(self.prior_key, content)
        self.assertIn(self.dispatch_key, content)
        challenge = self.guest_challenge()
        self.assertIsNotNone(challenge)
        self.assertEqual(len(challenge.split()), 2)

    def test_rotation_refuses_to_finalize_without_proof(self):
        self.write_guest_authorized_keys(self._marker_block(self.prior_key))
        self.run_setup()  # stage
        before = self.guest_authorized_keys()
        result = self.run_setup()  # rerun, no proof supplied
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(self.prior_key, self.guest_authorized_keys())
        self.assertIn(self.dispatch_key, self.guest_authorized_keys())
        self.assertEqual(self.guest_authorized_keys(), before)

    def test_rotation_refuses_finalize_on_wrong_proof(self):
        self.write_guest_authorized_keys(self._marker_block(self.prior_key))
        self.run_setup()  # stage, issues a challenge
        result = self.run_setup(DISPATCH_PROOF="not-the-nonce")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(self.prior_key, self.guest_authorized_keys())
        self.assertIn(self.dispatch_key, self.guest_authorized_keys())

    def test_valid_proof_finalizes_rotation_and_revokes_prior_key(self):
        self.write_guest_authorized_keys(self._marker_block(self.prior_key))
        self.run_setup()  # stage
        nonce = self.guest_challenge().split()[0]
        result = self.run_setup(DISPATCH_PROOF=nonce)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rotation complete", result.stdout)
        content = self.guest_authorized_keys()
        self.assertEqual(content, self._marker_block(self.dispatch_key))
        self.assertNotIn(self.prior_key, content)

    def test_expired_proof_is_refused(self):
        self.write_guest_authorized_keys(self._marker_block(self.prior_key))
        self.run_setup()  # stage
        nonce = self.guest_challenge().split()[0]
        expired = (self.guest_home() / ".agentos-dispatch-challenge")
        expired.write_text(f"{nonce} 1\n")  # epoch 1: far in the past
        result = self.run_setup(DISPATCH_PROOF=nonce)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expired", result.stderr)
        self.assertIn(self.prior_key, self.guest_authorized_keys())

    def test_unrelated_key_outside_managed_block_is_preserved_byte_for_byte(self):
        owner_key = "ssh-rsa AAAAowner owner_personal\n"
        self.write_guest_authorized_keys(
            self._marker_block(self.prior_key) + owner_key)
        self.run_setup()  # stage
        nonce = self.guest_challenge().split()[0]
        self.run_setup(DISPATCH_PROOF=nonce)  # finalize
        self.assertTrue(self.guest_authorized_keys().endswith(owner_key))

    def test_ambiguous_pre_marker_legacy_keys_refuse_convergence(self):
        self.write_guest_authorized_keys("ssh-rsa AAAAlegacy someone_else\n")
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ambiguous", result.stderr.lower())
        self.assertEqual(
            self.guest_authorized_keys(), "ssh-rsa AAAAlegacy someone_else\n")

    def test_owner_classified_legacy_key_is_no_longer_ambiguous(self):
        self.write_guest_authorized_keys(
            "# jamburgr-legacy-key (owner-reviewed, keep, unmanaged)\n"
            "ssh-rsa AAAAlegacy someone_else\n")
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        content = self.guest_authorized_keys()
        self.assertIn("ssh-rsa AAAAlegacy someone_else", content)
        self.assertIn(self.dispatch_key, content)


class DispatchKeyValidationTests(JamburgrVmSetupTestCase):
    def setUp(self):
        super().setUp()
        self._set_instance()

    def test_empty_key_file_rejected_before_guest_change(self):
        empty = self._key_file("empty.pub", "")
        result = self.run_setup(DISPATCH_PUBKEY_FILE=str(empty))
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(self.guest_authorized_keys())

    def test_multiple_keys_rejected_before_guest_change(self):
        multi = self._key_file("multi.pub", self.dispatch_key + "\n" + self.prior_key + "\n")
        result = self.run_setup(DISPATCH_PUBKEY_FILE=str(multi))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exactly one", result.stderr)
        self.assertIsNone(self.guest_authorized_keys())

    def test_malformed_key_rejected_before_guest_change(self):
        garbage = self._key_file("garbage.pub", "this is not a key\n")
        result = self.run_setup(DISPATCH_PUBKEY_FILE=str(garbage))
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(self.guest_authorized_keys())

    def test_fingerprint_mismatch_rejected_before_guest_change(self):
        result = self.run_setup(DISPATCH_PUBKEY_FINGERPRINT="SHA256:wrongwrongwrong")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fingerprint mismatch", result.stderr)
        self.assertIsNone(self.guest_authorized_keys())

    def test_missing_dispatch_pubkey_file_env_rejected(self):
        result = self.run_setup(DISPATCH_PUBKEY_FILE="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(self.guest_authorized_keys())


if __name__ == "__main__":
    unittest.main()
