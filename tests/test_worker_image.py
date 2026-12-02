"""Fly engine worker files: fly.exec.toml, the worker Dockerfile and its entrypoint.

Stdlib only (tomllib, re). These lint the checked-in files the operator
builds and deploys from; they never call flyctl or docker.
"""

from __future__ import annotations

from pathlib import Path
import re
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = 'containers/worker/Dockerfile'
ENTRYPOINT = 'containers/worker/entrypoint.sh'
FLY_CONFIG = 'fly.exec.toml'
OPERATIONS = 'docs/OPERATIONS.md'
ENGINES = ('claude', 'codex', 'grok', 'kimi', 'opencode', 'muse')
NPM_PINS = {
    'claude': '@anthropic-ai/claude-code@2.1.280',
    'codex': '@openai/codex@0.160.1',
    'opencode': 'opencode-ai@1.18.3',
}
BINARY_PINS = {
    'grok': 'https://x.ai/cli/grok-1.0.46-linux-x86_64',
    'kimi': 'https://code.kimi.com/kimi-code/binaries/0.27.0/kimi-code-linux-x64',
    'muse': 'https://lookaside.facebook.com/lookaside/muse/download/'
            '?channel=muse&version=1.4.3-R5018.1&file=muse-x86-linux',
}
# Credential-shaped words. No ENV, ARG, COPY, ADD or LABEL instruction and no
# fly.exec.toml env entry may carry one. The runtime secret names below are
# documented in docs/OPERATIONS.md and may appear only in comments and docs.
CREDENTIAL_SHAPE = re.compile(
    r'TOKEN|KEY|SECRET|PASSWORD|auth\.json|credentials|\.netrc', re.IGNORECASE)
RUNTIME_SECRET_NAMES = ('CLAUDE_CODE_OAUTH_TOKEN', 'XAI_API_KEY', 'OPENCODE_API_KEY')
STAGER = 'agentos.runner.engine_credentials'
LOGIN = re.compile(
    r'\b(?:claude|codex|grok|kimi|muse|opencode)\s+(?:login|setup-token|auth\s+login)\b')


def read(path):
    return (ROOT / path).read_text(encoding='utf-8')


def instructions(dockerfile):
    """Dockerfile instructions with continuation lines joined; comments dropped."""
    joined, current = [], ''
    for line in dockerfile.splitlines():
        if not current and (not line.strip() or line.lstrip().startswith('#')):
            continue
        current += line.rstrip('\\').strip() + ' '
        if not line.rstrip().endswith('\\'):
            joined.append(current.strip())
            current = ''
    return joined


class FlyExecConfigTest(unittest.TestCase):
    def setUp(self):
        self.text = read(FLY_CONFIG)
        self.config = tomllib.loads(self.text)

    def test_template_has_no_public_service_and_mounts_one_volume_at_data(self):
        for key in ('http_service', 'services'):
            self.assertNotIn(key, self.config, f'{key} would allocate a public address')
        self.assertNotIn('app', self.config, 'the app name is passed with --app')
        mounts = self.config['mounts']
        self.assertEqual(len(mounts), 1)
        self.assertEqual(mounts[0]['destination'], '/data')
        self.assertRegex(mounts[0]['initial_size'], r'^[1-9][0-9]*gb$')
        self.assertEqual(self.config['build']['dockerfile'], DOCKERFILE)
        self.assertEqual(self.config['vm'], [{'size': 'performance-4x', 'memory': '8gb'}])
        self.assertEqual(self.config['primary_region'], 'lax')
        self.assertEqual(self.config['kill_signal'], 'SIGTERM')
        # flyctl accepts never, always and on-failure; the core owns starts.
        self.assertEqual(self.config['restart'], [{'policy': 'never'}])

    def test_environment_names_the_volume_and_carries_no_secret(self):
        env = self.config['env']
        self.assertEqual(env['AGENTOS_VOLUME'], self.config['mounts'][0]['destination'])
        self.assertNotIn('AGENTOS_EXEC_ENGINE', env, 'the engine is passed with --env')
        for name, value in env.items():
            self.assertIsInstance(value, str)
            self.assertNotRegex(name, CREDENTIAL_SHAPE)
            self.assertNotRegex(value, CREDENTIAL_SHAPE)
        self.assertNotRegex(self.text, r'sk-ant-|xai-[A-Za-z0-9]{8}')


class WorkerImageTest(unittest.TestCase):
    def setUp(self):
        self.dockerfile = read(DOCKERFILE)
        self.instructions = instructions(self.dockerfile)
        self.runs = [line for line in self.instructions if line.startswith('RUN ')]

    def test_base_and_system_packages(self):
        self.assertEqual(self.instructions[0], 'FROM python:3.14-slim-trixie')
        apt = next(line for line in self.runs if 'apt-get install' in line)
        # openssh-client: audit packages sign with ssh-keygen; without it every Build
        # that verifies tests.test_audit_package failed on a worker (2026-10-29).
        for package in ('bubblewrap', 'nftables', 'git', 'ca-certificates', 'util-linux', 'openssh-client'):
            self.assertRegex(apt, rf'\s{re.escape(package)}(\s|$)', package)
        self.assertIn('rm -rf /var/lib/apt/lists/*', apt)

    def test_every_engine_cli_and_node_is_pinned(self):
        npm = [line for line in self.runs if 'npm install' in line]
        self.assertEqual(len(npm), 1)
        arguments = npm[0].split('npm install', 1)[1].split('&&', 1)[0].split()
        packages = [token for token in arguments if not token.startswith(('-', '/'))]
        self.assertEqual(sorted(packages), sorted(NPM_PINS.values()))
        for package in packages:
            self.assertRegex(package, r'^(@[a-z0-9-]+/)?[a-z0-9-]+@\d+\.\d+\.\d+$')
        for url in BINARY_PINS.values():
            self.assertIn(url, self.dockerfile)
        self.assertIn('https://nodejs.org/dist/v24.21.0/node-v24.21.0-linux-x64.tar.xz',
                      self.dockerfile)
        # Every fetched file is checked against a literal digest before use.
        downloads = re.findall(r'curl -fsSL \S+ -o (/tmp/\S+)', self.dockerfile)
        self.assertEqual(len(downloads), 1 + len(BINARY_PINS))
        for target in downloads:
            self.assertRegex(self.dockerfile, rf"'[0-9a-f]{{64}}  {re.escape(target)}'")
        self.assertEqual(self.dockerfile.count('sha256sum -c'), 2)
        for line in self.runs:
            for command in line.removeprefix('RUN ').split(' && '):
                if command.startswith('curl '):
                    self.assertNotIn('|', command, 'nothing is piped from curl')
            self.assertNotRegex(line, r'\|\s*(ba|z)?sh\b')
            self.assertNotRegex(line, r'install\.sh|@latest|(^|&& )npx\s')

    def test_postgres_server_comes_from_the_core_images_pgdg_source_without_a_cluster(self):
        from agentos.runner.worker_contract import CELL_POSTGRES_LABEL
        step = next(line for line in self.runs if 'postgresql-18' in line)
        source = 'https://apt.postgresql.org/pub/repos/apt trixie-pgdg main'
        self.assertIn(source, step)
        self.assertIn(source, read('containers/core/Dockerfile'))
        # The key is the one trixie's postgresql-common ships: nothing is fetched.
        self.assertIn('[signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.gpg]', step)
        self.assertNotIn('curl', step)
        cluster_off = "echo 'create_main_cluster = false' >> /etc/postgresql-common/createcluster.conf"
        self.assertLess(step.index(cluster_off), step.index('install -y --no-install-recommends postgresql-18'))
        self.assertIn("/usr/lib/postgresql/18/bin/initdb --version | grep -q '(PostgreSQL) 18\\.'", step)
        self.assertIn('test -z "$(pg_lsclusters --no-header)"', step)
        self.assertIn(CELL_POSTGRES_LABEL, self.instructions)
        # tests/native_case.py finds the server where the package installs it.
        self.assertIn('Path("/usr/lib/postgresql/18/bin")', read('tests/native_case.py'))

    def test_build_proves_each_installed_version(self):
        check = next(line for line in self.runs if 'engine-version' in line)
        self.assertIn('for engine in ' + ' '.join(ENGINES) + '; do', check)
        for engine in ENGINES:
            self.assertRegex(check, rf"grep -[a-zE]+ '\^?engine-version {engine}: ")
        self.assertIn('rm -rf "$probe"', check)
        self.assertIn('HOME="$probe"', check)

    def test_no_credential_enters_any_layer(self):
        for line in self.instructions:
            keyword = line.split(maxsplit=1)[0]
            if keyword in {'ENV', 'ARG', 'COPY', 'ADD', 'LABEL'}:
                self.assertNotRegex(line, CREDENTIAL_SHAPE, line)
            self.assertNotIn(keyword, {'ARG', 'ADD'}, line)
        copies = [line for line in self.instructions if line.startswith('COPY ')]
        self.assertEqual(copies, ['COPY pyproject.toml ./', 'COPY agentos ./agentos',
                                  'COPY containers/worker ./containers/worker'])
        for line in self.runs:
            self.assertNotRegex(line, LOGIN, 'logins are owner actions on the Machine')
            self.assertNotRegex(line, CREDENTIAL_SHAPE, line)
            for name in RUNTIME_SECRET_NAMES:
                self.assertNotIn(name, line)

    def test_the_python_library_is_compiled_once_at_build_time(self):
        # No run may write compiled files, so a library left uncompiled is
        # compiled again by every Python process a test starts.
        self.assertIn('PYTHONDONTWRITEBYTECODE=1', self.dockerfile)
        install = next(line for line in self.runs if 'pip install' in line)
        self.assertIn('python3 -m compileall -q /usr/local/lib/python3.14', install)
        self.assertLess(install.index('pip install'), install.index('compileall'),
                        'installed packages are compiled too')

    def test_run_user_is_not_root_and_home_is_on_the_volume(self):
        self.assertFalse(any(line.startswith('USER ') for line in self.instructions),
                         'the entrypoint drops privileges after taking the volume')
        self.assertIn('useradd --uid 10001 --home-dir /data/home --no-create-home', self.dockerfile)
        self.assertIn('ENTRYPOINT ["/opt/agentos/containers/worker/entrypoint.sh"]', self.dockerfile)
        self.assertIn('chmod 0755 containers/worker/entrypoint.sh', self.dockerfile)
        self.assertEqual(self.instructions[-1], 'CMD ["sleep", "infinity"]')

    def test_adapters_resolve_the_pinned_binaries(self):
        from agentos.runner import claude, codex, kimi, muse, opencode
        for module in (claude, codex, kimi, muse):
            self.assertIn(Path(f'/usr/local/bin/{module.__name__.rsplit(".", 1)[1]}'),
                          module._CANDIDATES)
        self.assertIn('/usr/local/bin/opencode', opencode.OPENCODE_EXECUTABLE_CANDIDATES)
        # grok's default candidates are under HOME; the image names the binary.
        self.assertIn('AGENTOS_GROK_BIN=/usr/local/bin/grok', self.dockerfile)
        for module in (claude, codex, kimi, muse, opencode):
            self.assertTrue(module.SAFE_TOOL_PATH.startswith('/usr/local/bin:'))


class WorkerEntrypointTest(unittest.TestCase):
    def setUp(self):
        self.entrypoint = read(ENTRYPOINT)

    def test_hands_the_volume_to_agentos_then_drops_privileges(self):
        self.assertTrue(self.entrypoint.startswith('#!/bin/sh\n'))
        self.assertIn('set -eu', self.entrypoint)
        self.assertIn('chown agentos:agentos "$volume"', self.entrypoint)
        self.assertIn('export HOME="$volume/home"', self.entrypoint)
        self.assertIn('export TMPDIR="$volume/tmp"', self.entrypoint)
        last = [line.strip() for line in self.entrypoint.splitlines() if line.strip()][-3:]
        self.assertEqual(last[0], f'exec python3 -I -B -m {STAGER} -- \\')
        self.assertTrue(last[1].startswith('setpriv --reuid=agentos --regid=agentos'))
        self.assertIn('--no-new-privs "$@"', last[2])
        self.assertNotIn('chown -R', self.entrypoint, 'login state keeps its own modes')

    def test_refuses_an_unknown_engine_and_never_reads_a_credential_itself(self):
        self.assertIn('    ' + '|'.join(ENGINES) + ') ;;', self.entrypoint)
        self.assertIn('exit 64', self.entrypoint)
        # The shell only names the stager module; the stager moves the secret.
        code = '\n'.join(line for line in self.entrypoint.splitlines()
                         if not line.lstrip().startswith('#')).replace(STAGER, '')
        self.assertNotRegex(code, CREDENTIAL_SHAPE)
        self.assertNotRegex(code, LOGIN)
        for name in RUNTIME_SECRET_NAMES:
            self.assertNotIn(name, code)

    def test_stager_covers_exactly_the_documented_runtime_secrets(self):
        from agentos.runner import engine_credentials
        self.assertEqual(engine_credentials.SECRET_NAMES, RUNTIME_SECRET_NAMES)
        self.assertEqual(engine_credentials.ENGINE_ENV, 'AGENTOS_EXEC_ENGINE')


class OperationsRunbookTest(unittest.TestCase):
    def test_runbook_covers_every_engine_app_without_a_secret_value(self):
        text = read(OPERATIONS)
        start = text.index('### Fly engine workers')
        section = text[start:text.index('\n## ', start)]
        for engine in ENGINES:
            self.assertIn(f'agentos-exec-{engine}', section)
        for name in RUNTIME_SECRET_NAMES:
            self.assertIn(name, section)
        self.assertIn('fly secrets import --stage', section)
        self.assertIn('fly ssh console', section)
        self.assertIn('codex login --device-auth', section)
        self.assertIn('kimi login', section)
        self.assertNotRegex(section, r'sk-ant-[A-Za-z0-9]|xai-[A-Za-z0-9]{8}')

    def test_owner_steps_match_the_code(self):
        from agentos.runner import engine_credentials
        text = read(OPERATIONS)
        start = text.index('### Fly engine workers')
        section = text[start:text.index('\n## ', start)]
        self.assertIn('/data/home/' + engine_credentials.WORKER_CREDENTIAL_DIR.as_posix(), section)
        for engine, (name, filename) in engine_credentials.ENGINE_SECRETS.items():
            self.assertIn(f"printf '{name}=%s\\n' \"$value\" | fly secrets import --stage "
                          f"--app agentos-exec-{engine}", section)
            self.assertIn(f'`{filename}`', section)
            self.assertRegex(section, rf'python3 tools/fly_exec_provision\.py --image \S+ {engine}\n')
        for engine in ('codex', 'kimi', 'muse'):
            self.assertIn(f'fly ssh console -u agentos --app agentos-exec-{engine}', section)
        # A key is read at a hidden prompt and never typed on a command line.
        self.assertEqual(section.count("stty -echo; IFS= read -r value; stty echo"), 3)
        self.assertNotIn('fly secrets set', section)


if __name__ == '__main__':
    unittest.main()
