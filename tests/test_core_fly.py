"""Hosted core deployment files: fly.core.toml, the core Dockerfile and its entrypoint.

Stdlib only (tomllib, re). These lint the checked-in files the operator
launches from; they never call flyctl or docker. The registry readiness
cases drive the deploy driver's gate image preparation through recorded
HTTP statuses and a fake run seam: no network, git or subprocess.
"""

from __future__ import annotations

import base64
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import tomllib
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FLY = ROOT / 'fly.core.toml'
CORE = ROOT / 'containers' / 'core'
SECRET_NAMES = ('TS_AUTHKEY', 'AGENTOS_AGENT_TOKEN')


class FlyCoreConfigTest(unittest.TestCase):
    def setUp(self):
        self.text = FLY.read_text(encoding='utf-8')
        self.config = tomllib.loads(self.text)

    def test_one_machine_one_volume_in_lax_with_no_public_service(self):
        self.assertEqual(self.config['app'], 'agentos-core')
        self.assertEqual(self.config['primary_region'], 'lax')
        for key in ('http_service', 'services'):
            self.assertNotIn(key, self.config, f'{key} would allocate a public address')
        mounts = self.config['mounts']
        self.assertEqual(len(mounts), 1)
        self.assertEqual(mounts[0]['destination'], '/data')
        self.assertEqual(mounts[0]['source'], 'agentos_core_data')
        self.assertEqual(self.config['build']['dockerfile'], 'containers/core/Dockerfile')
        self.assertEqual(self.config['restart'], [{'policy': 'always'}])
        self.assertEqual(len(self.config['vm']), 1)
        self.assertEqual(
            self.config['vm'][0],
            {'size': 'performance-8x', 'memory': '16gb'},
            msg='fly.core.toml must keep the core on performance-8x with 16gb; see docs/OPERATIONS.md Linux core on Fly',
        )
        # The merge gate offloads to Fly gate Machines; the core never runs candidate tests.
        self.assertEqual(self.config['env']['AGENTOS_FLY_GATE_APP'], 'agentos-stage1-probe')
        self.assertEqual(self.config['env']['AGENTOS_FLY_GATE_IMAGE'], 'registry.fly.io/agentos-stage1-probe')
        self.assertNotIn('AGENTOS_FLY_GATE_ALLOW_LOCAL_FALLBACK', self.config['env'])
        self.assertEqual(self.config['env']['AGENTOS_FLY_GATE_REQUIRED'], '1')
        # The core's own release path (agentos/core_release.py) clones this
        # repository; the watcher Machine lives in the gate app above.
        self.assertEqual(self.config['env']['AGENTOS_CORE_RELEASE_REPOSITORY'], 'btmerr/agent-os-v1')
        self.assertEqual(self.config['kill_signal'], 'SIGTERM')

    def test_health_check_reaches_readiness_through_the_loopback_relay(self):
        from agentos.core_supervisor import HEALTH_PORT
        checks = self.config['checks']
        self.assertEqual(list(checks), ['readiness'])
        check = checks['readiness']
        self.assertEqual((check['type'], check['port'], check['path'], check['method']),
                         ('http', HEALTH_PORT, '/api/v1/readiness', 'GET'))
        for key in ('interval', 'timeout', 'grace_period'):
            self.assertRegex(check[key], r'^[1-9][0-9]*s$')

    def test_environment_selects_the_hosted_boot_and_carries_no_secret(self):
        env = self.config['env']
        self.assertEqual(env['AGENTOS_STATE_ROOT'], '/data/agentos')
        self.assertTrue(env['AGENTOS_STATE_ROOT'].startswith(env['AGENTOS_VOLUME'] + '/'))
        self.assertEqual(env['AGENTOS_CORE_REQUIRE_CHECKPOINT'], '1')
        self.assertEqual(env['AGENTOS_CORE_TAILSCALE'], '1')
        # The node key survives emptying the state root for the cutover restore.
        self.assertTrue(env['AGENTOS_TAILSCALE_STATE'].startswith(env['AGENTOS_VOLUME'] + '/'))
        self.assertFalse(env['AGENTOS_TAILSCALE_STATE'].startswith(env['AGENTOS_STATE_ROOT']))
        self.assertTrue(env['AGENTOS_CORE_CHECKPOINT'].startswith(env['AGENTOS_VOLUME'] + '/'))
        self.assertEqual(env['AGENTOS_PUBLIC_URL'],
                         f"https://{env['AGENTOS_TS_HOSTNAME']}.example.ts.net")
        self.assertRegex(env['AGENTOS_POSTGRES_SHARED_BUFFERS'], r'^[1-9][0-9]*(MB|GB)$')
        for name in SECRET_NAMES:
            self.assertNotIn(name, env)
        self.assertNotRegex(self.text, r'tskey-[A-Za-z0-9-]+')
        for value in env.values():
            self.assertIsInstance(value, str)


class CoreImageTest(unittest.TestCase):
    def setUp(self):
        self.dockerfile = (CORE / 'Dockerfile').read_text(encoding='utf-8')
        self.entrypoint = (CORE / 'entrypoint.sh').read_text(encoding='utf-8')

    def test_image_installs_gh_from_githubs_signed_repository(self):
        self.assertIn('signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg', self.dockerfile)
        self.assertIn('https://cli.github.com/packages stable main', self.dockerfile)
        self.assertIn('postgresql-18 postgresql-client-18 tailscale gh', self.dockerfile)
        # Verification runs contained: bubblewrap must pass its write self-test.
        self.assertIn('bubblewrap', self.dockerfile)
        self.assertIn('nftables', self.dockerfile)
        # Git reaches the GitHub origin (ls-remote, push) through gh and GH_TOKEN.
        self.assertIn("git config --system credential.https://github.com.helper '!gh auth git-credential'",
                      self.dockerfile)

    def test_image_installs_postgres_18_and_tailscale_from_signed_repositories(self):
        self.assertTrue(re.search(r'^FROM python:3\.14-slim-trixie$', self.dockerfile, re.MULTILINE))
        self.assertIn('postgresql-18 postgresql-client-18 tailscale', self.dockerfile)
        self.assertIn('signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.gpg', self.dockerfile)
        self.assertIn('https://pkgs.tailscale.com/stable/debian/trixie.noarmor.gpg', self.dockerfile)
        self.assertIn('[signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] '
                      'https://pkgs.tailscale.com/stable/debian trixie main', self.dockerfile)
        self.assertIn('/usr/lib/postgresql/18/bin', self.dockerfile)

    def test_image_installs_every_extra_the_protected_proofs_declare(self):
        # The core's deploy gate runs the protected tools/postgres_*_proof.py
        # checks; each REQUIRED_EXTRAS entry names a pyproject extra whose
        # absence is an infrastructure red (2026-10-13: duckdb missing). The
        # browser extra also supports the Brain's Linux browser worker.
        match = re.search(r"pip install --no-cache-dir -e '\.\[([^\]]+)\]'", self.dockerfile)
        self.assertIsNotNone(match, 'the image installs the checkout with named extras')
        installed = set(match.group(1).split(','))
        declared = set()
        for path in sorted((ROOT / 'tools').glob('postgres_*_proof.py')):
            line = re.search(r'^REQUIRED_EXTRAS = \((.*)\)$', path.read_text(encoding='utf-8'), re.MULTILINE)
            if line:
                declared.update(extra for _name, extra in re.findall(r'\("(\w+)", "(\w+)"\)', line.group(1)))
        self.assertEqual(declared, {'analytics', 'browser'})
        self.assertLessEqual({'postgres', *declared}, installed)

    def test_image_installs_pinned_playwright_and_shared_chromium(self):
        project = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
        self.assertEqual(project['project']['optional-dependencies']['browser'], ['playwright==1.61.0'])
        self.assertIn("-e '.[postgres,analytics,browser]'", self.dockerfile)
        self.assertIn('PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright', self.dockerfile)
        self.assertIn('python3 -m playwright install --with-deps chromium', self.dockerfile)
        self.assertIn('chmod -R a+rX /opt/ms-playwright', self.dockerfile)
        self.assertLess(self.dockerfile.index('PLAYWRIGHT_BROWSERS_PATH='),
                        self.dockerfile.index('python3 -m playwright install'))

    def test_every_gpg_invocation_is_non_interactive_and_reads_a_file(self):
        # Fly's depot builder has no tty: `curl | gpg --dearmor` failed with
        # "cannot open /dev/tty" reported as a curl write error (2026-10-07).
        # Instructions only, and a command word only: comments mention gpg and
        # keyring file names end in ".gpg".
        instructions = '\n'.join(line for line in self.dockerfile.splitlines()
                                 if not line.lstrip().startswith('#'))
        invocations = re.findall(r'(?<![.\w/])gpg\s[^\\\n]*', instructions)
        self.assertTrue(invocations)
        for invocation in invocations:
            self.assertIn('--batch', invocation, invocation)
            self.assertIn('--dearmor -o ', invocation, invocation)
            self.assertRegex(invocation, r' /tmp/[a-z]+\.asc\s*$')
        self.assertNotRegex(instructions, r'\|\s*gpg\b')
        self.assertNotRegex(instructions, r'curl[^\n]*\|')
        self.assertIn('util-linux', self.dockerfile, 'setpriv ships in util-linux')
        # The only build arguments are the build identity; never a secret.
        allowed = {'ARG AGENTOS_BUILD_COMMIT=""', 'ARG AGENTOS_BUILD_TREE=""'}
        for line in self.dockerfile.splitlines():
            self.assertFalse(line.startswith('USER '), line)
            if line.startswith('ARG '):
                self.assertIn(line, allowed)
        for name in SECRET_NAMES:
            self.assertNotRegex(self.dockerfile, rf'ENV .*{name}=')

    def test_build_stamp_comes_only_from_the_identity_arguments(self):
        # A stamp copied in with the build context must never survive.
        self.assertIn('RUN rm -f /opt/agentos/build-stamp.json', self.dockerfile)
        self.assertLess(self.dockerfile.index('COPY . .'),
                        self.dockerfile.index('RUN rm -f /opt/agentos/build-stamp.json'))
        self.assertIn('"$AGENTOS_BUILD_COMMIT" "$AGENTOS_BUILD_TREE"', self.dockerfile)

    def test_entrypoint_hands_the_volume_to_agentos_then_drops_privileges(self):
        self.assertTrue(self.entrypoint.startswith('#!/bin/sh\n'))
        self.assertIn('set -eu', self.entrypoint)
        self.assertIn('chown agentos:agentos "$volume"', self.entrypoint)
        self.assertIn('export TMPDIR="$volume/tmp"', self.entrypoint)
        self.assertIn('export AGENTOS_REPORT_ROOT="$volume/reports"', self.entrypoint)
        self.assertNotIn('/dev/shm', self.entrypoint)
        self.assertIn('export GH_CONFIG_DIR="$volume/gh"', self.entrypoint)
        self.assertIn('export HOME="$volume/home"', self.entrypoint)
        # The merge gate builds its per-candidate image with Fly's remote builder.
        self.assertIn('flyctl_0.4.115_Linux_x86_64.tar.gz', self.dockerfile)
        # The merge gate reads Machine logs with `fly logs`.
        self.assertIn('ln -s flyctl /usr/local/bin/fly', self.dockerfile)
        # The Mac gate reaches a Mac over SSH; ssh resolves ~/.ssh from the
        # passwd entry, and the userspace tailscale needs its own proxy.
        self.assertIn('useradd --home-dir /data/home --uid 10001 agentos', self.dockerfile)
        self.assertIn('ProxyCommand tailscale --socket /data/agentos/core/tailscaled.sock nc %%h %%p', self.dockerfile)
        self.assertIn('openssh-client', self.dockerfile)
        # The deploy child imports agentos from the deploy checkout; the
        # image must name its build stamp explicitly.
        self.assertIn('AGENTOS_BUILD_STAMP=/opt/agentos/build-stamp.json', self.dockerfile)

        self.assertIn('chown -R agentos:agentos "$volume/restore"', self.entrypoint)
        self.assertIn("-name '*.pyc' ! -perm -o+r", self.entrypoint)
        self.assertIn("-exec chmod a+r '{}' + 2>/dev/null || true", self.entrypoint)
        last = [line for line in self.entrypoint.splitlines() if line.strip()][-2:]
        self.assertTrue(last[0].startswith('exec setpriv --reuid=agentos --regid=agentos'))
        self.assertIn('--no-new-privs "$@"', last[1])
        self.assertIn('ENTRYPOINT ["/opt/agentos/containers/core/entrypoint.sh"]', self.dockerfile)
        self.assertIn('chmod 0755 containers/core/entrypoint.sh', self.dockerfile)
        self.assertEqual(self.dockerfile.rstrip().splitlines()[-1],
                         'CMD ["python3", "-m", "agentos.core_supervisor"]')


class _Clock:
    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class _Registry:
    """Replays recorded manifest GET statuses; the last one repeats."""

    def __init__(self, statuses, events=None):
        self.statuses, self.calls = list(statuses), []
        self.events = events if events is not None else []

    def __call__(self, url, headers):
        self.calls.append((url, dict(headers)))
        self.events.append(('registry', url))
        return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]


class FlyGateRegistryReadinessTest(unittest.TestCase):
    """deploy.py hands the gate runner only an image the registry serves."""

    TOKEN = 'FlyV1 sentinel-registry-token'
    APP = 'agentos-stage1-probe'
    REPOSITORY = 'registry.fly.io/agentos-stage1-probe'
    DIGEST = 'sha256:' + 'cd' * 32
    CANDIDATE = 'ab' * 20

    def setUp(self):
        from agentos import deploy
        self.deploy = deploy
        scratch = tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT'))
        self.addCleanup(scratch.cleanup)
        self.state = Path(scratch.name)
        (self.state / 'fly-api-token').write_text(self.TOKEN + '\n', encoding='utf-8')
        self.config = deploy.DeployConfig(repo=self.state / 'repo', python=Path('python3'),
                                          state_root=self.state)
        self.events, self.clock = [], _Clock()

    def deployer(self, registry):
        def run(argv, **kwargs):
            self.events.append(('run', tuple(argv[:3])))
            if argv[0] == 'flyctl':
                return subprocess.CompletedProcess(
                    argv, 0, f'image: {self.REPOSITORY}:gate-{self.CANDIDATE[:12]}@{self.DIGEST}\n', '')
            if '--metadata-file' in argv:
                Path(argv[argv.index('--metadata-file') + 1]).write_text(
                    json.dumps({'containerimage.digest': self.DIGEST}), encoding='utf-8')
            return subprocess.CompletedProcess(argv, 0, '', '')
        return self.deploy.Deployer(self.config, run=run, popen=None, opener=None,
                                    sleep=self.clock.sleep, monotonic=self.clock.monotonic,
                                    registry_http=registry)

    def prepare(self, registry, *, docker, fallback=False):
        which = {'docker': '/usr/bin/docker' if docker else None, 'flyctl': '/usr/bin/flyctl'}
        settings = {self.deploy.FLY_GATE_IMAGE_VAR: self.REPOSITORY,
                    self.deploy.FLY_GATE_APP_VAR: self.APP,
                    self.deploy.FLY_GATE_REGION_VAR: 'lax'}
        if fallback:
            settings[self.deploy.FLY_GATE_FALLBACK_VAR] = '1'
        stderr = io.StringIO()
        deployer = self.deployer(registry)
        self.timing = deployer._deployment_timing = self.deploy.DeploymentTiming(
            self.CANDIDATE, self.clock.monotonic)
        with mock.patch.dict(os.environ, settings), redirect_stderr(stderr), \
                mock.patch('agentos.deploy.shutil.which', side_effect=which.get), \
                mock.patch('agentos.deploy.policy_mod.get_int', return_value=1):
            if not fallback:
                os.environ.pop(self.deploy.FLY_GATE_FALLBACK_VAR, None)
            result = deployer._prepare_fly_gate(self.CANDIDATE, self.state)
        return result, stderr.getvalue()

    def test_helper_polls_the_exact_digest_with_basic_auth_until_200(self):
        registry = _Registry([404, 404, 200])
        served, observation = self.deploy.fly_registry_serves(
            self.APP, self.DIGEST, self.TOKEN, http=registry,
            sleep=self.clock.sleep, monotonic=self.clock.monotonic)
        self.assertTrue(served)
        self.assertEqual((observation['polls'], observation['last_status']), (3, 200))
        self.assertEqual(self.clock.sleeps, [2, 2])
        url = f'https://registry.fly.io/v2/{self.APP}/manifests/{self.DIGEST}'
        self.assertEqual([call[0] for call in registry.calls], [url] * 3)
        headers = registry.calls[0][1]
        self.assertEqual(headers['Authorization'],
                         'Basic ' + base64.b64encode(f'x:{self.TOKEN}'.encode()).decode())
        self.assertEqual(headers['Accept'].split(', '), [
            'application/vnd.oci.image.manifest.v1+json',
            'application/vnd.oci.image.index.v1+json',
            'application/vnd.docker.distribution.manifest.v2+json',
            'application/vnd.docker.distribution.manifest.list.v2+json'])

    def test_helper_gives_up_after_120_seconds_without_a_200(self):
        registry = _Registry([404])
        served, observation = self.deploy.fly_registry_serves(
            self.APP, self.DIGEST, self.TOKEN, http=registry,
            sleep=self.clock.sleep, monotonic=self.clock.monotonic)
        self.assertFalse(served)
        self.assertEqual(observation, {
            'repository': self.REPOSITORY, 'digest': self.DIGEST, 'polls': 61,
            'elapsed_seconds': 120, 'last_status': 404, 'last_error': None})
        self.assertEqual(self.clock.now, 120)
        self.assertEqual(len(registry.calls), 61)
        frozen = _Registry([503])
        served, observation = self.deploy.fly_registry_serves(
            self.APP, self.DIGEST, self.TOKEN, http=frozen,
            sleep=lambda seconds: None, monotonic=lambda: 0.0)
        self.assertFalse(served)
        self.assertEqual(observation['last_status'], 503)
        self.assertEqual(len(frozen.calls), 61, 'a frozen clock cannot spin forever')

    def test_both_push_paths_return_the_served_image_unchanged(self):
        image = f'{self.REPOSITORY}@{self.DIGEST}'
        for docker in (False, True):
            with self.subTest(docker=docker):
                self.events.clear()
                self.clock.sleeps.clear()
                registry = _Registry([404, 404, 200], self.events)
                (options, token), stderr = self.prepare(registry, docker=docker)
                self.assertEqual(options[options.index('--fly-image') + 1], image)
                self.assertEqual(token, self.TOKEN)
                self.assertEqual(self.clock.sleeps, [2, 2])
                push = max(index for index, event in enumerate(self.events)
                           if event[1][:3] in (('flyctl', 'deploy', '--app'),
                                               ('docker', 'buildx', 'build')))
                self.assertEqual([event[0] for event in self.events[push + 1:]], ['registry'] * 3)
                self.assertTrue(all(url.endswith('/manifests/' + self.DIGEST)
                                    for kind, url in self.events if kind == 'registry'))
                self.assertNotIn('Fly offload unavailable', stderr)
                self.assertNotIn(self.TOKEN, stderr)

    def test_unserved_image_is_the_image_unpublished_fallback_without_the_token(self):
        for docker in (False, True):
            with self.subTest(docker=docker, fallback=False):
                with self.assertRaises(self.deploy.FlyGateUnavailable) as raised:
                    self.prepare(_Registry([404]), docker=docker)
                self.assertEqual(str(raised.exception), 'fly_gate_unavailable: image_unpublished')
            with self.subTest(docker=docker, fallback=True):
                result, stderr = self.prepare(_Registry([404]), docker=docker, fallback=True)
                self.assertEqual(result, ([], ''))
                self.assertIn('(image_unpublished)', stderr)
                detail = self.timing.snapshot('fallback')['preparation_detail']
                self.assertEqual(self.timing.preparation_outcome, 'image_unpublished')
                self.assertEqual(detail['digest'], self.DIGEST)
                self.assertEqual(detail['repository'], self.REPOSITORY)
                self.assertGreater(detail['polls'], 0)
                self.assertEqual(detail['elapsed_seconds'], 120)
                self.assertEqual(detail['last_status'], 404)
                self.assertIsNone(detail['last_error'])
                if not docker:
                    self.assertEqual(detail['build_output_digest_lines'], [
                        f'image: {self.REPOSITORY}:gate-{self.CANDIDATE[:12]}@{self.DIGEST}'])
                for leaked in (self.TOKEN, 'sentinel-registry-token',
                               base64.b64encode(f'x:{self.TOKEN}'.encode()).decode()):
                    self.assertNotIn(leaked, stderr + repr(result) + json.dumps(detail))

    def test_raising_registry_seam_records_the_exception_class_without_the_token(self):
        def raising(url, headers):
            raise ConnectionResetError('reset ' + headers['Authorization'])
        for docker in (False, True):
            with self.subTest(docker=docker):
                result, stderr = self.prepare(raising, docker=docker, fallback=True)
                self.assertEqual(result, ([], ''))
                self.assertIn('(image_unpublished)', stderr)
                self.assertEqual(self.timing.preparation_outcome, 'image_unpublished')
                detail = self.timing.preparation_detail
                self.assertEqual(detail['last_error'], 'ConnectionResetError')
                self.assertIsNone(detail['last_status'])
                self.assertGreater(detail['polls'], 0)
                for leaked in (self.TOKEN, 'sentinel-registry-token',
                               base64.b64encode(f'x:{self.TOKEN}'.encode()).decode()):
                    self.assertNotIn(leaked, stderr + json.dumps(detail))

    def test_digest_lines_are_capped_clipped_and_redacted(self):
        output = ''.join(f'digest: sha256:{index} {self.TOKEN} {"x" * 400}\n' for index in range(8))
        lines = self.deploy.Deployer._digest_lines(
            subprocess.CompletedProcess([], 0, 'noise\n' + output, ''), self.TOKEN)
        self.assertEqual(len(lines), 5)
        self.assertTrue(all(len(line) <= 300 for line in lines))
        self.assertNotIn('sentinel-registry-token', json.dumps(lines))


if __name__ == '__main__':
    unittest.main()
