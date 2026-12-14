#!/usr/bin/env python3
"""Offline test of the real entrypoint, using only fresh disposable volumes."""
import argparse
import json
import os
import subprocess
import sys
import time
import uuid


class Smoke:
    def __init__(self, engine, image):
        self.engine, self.image = engine, image
        self.prefix = 'openruyi-smoke-' + uuid.uuid4().hex[:12]
        self.containers, self.volumes = [], []
        self.mapping = []
        if engine == 'podman' and self.run('info', '--format', '{{.Host.Security.Rootless}}').stdout.strip() == 'true':
            self.mapping = ['--userns=keep-id:uid=10001,gid=10001']

    def run(self, *args, check=True, timeout=40):
        result = subprocess.run([self.engine, *args], text=True, capture_output=True, timeout=timeout)
        if check and result.returncode:
            raise RuntimeError(f'{args[0]} failed: {result.stderr.strip()}')
        return result

    def fixture(self, mode):
        generation = mode + '-' + uuid.uuid4().hex[:8]
        volumes = []
        for role in ('config', 'data'):
            name = f'{self.prefix}-{generation}-{role}'
            self.run('volume', 'create', name)
            self.volumes.append(name)
            volumes.append(name)
        # The fixture owns even an empty volume's permissions; engine copy-up
        # must not replace them with the image directory's ownership/mode.
        helper = f'{self.prefix}-{generation}-prepare'
        self.containers.append(helper)
        self.run('run', '--rm', '--name', helper, '--network', 'none', *self.mapping, '--user', '0',
                 '-e', 'TRACKER_SPEC_REPO=', '-e', 'PYTHONDONTWRITEBYTECODE=1',
                 '-v', f'{volumes[0]}:/config:nocopy', '-v', f'{volumes[1]}:/data:nocopy',
                 '--entrypoint', '/opt/venv/bin/python', self.image,
                 '/app/backend/tests/container_smoke_fixture.py', mode)
        self.containers.remove(helper)
        return volumes

    def start(self, label, volumes, *, root=False, persistent=True):
        name = f'{self.prefix}-{label}'
        self.containers.append(name)
        self.run('run', '-d', '--name', name, '--network', 'none', *self.mapping,
                 '--read-only', '--cap-drop=all', '--security-opt=no-new-privileges',
                 '--tmpfs', '/tmp:rw,nosuid,nodev,size=128m,mode=1777',
                 '-v', f'{volumes[0]}:/config:ro,nocopy',
                 *(['-v', f'{volumes[1]}:/data:rw,nocopy'] if persistent else
                   ['--tmpfs', '/data:rw,nosuid,nodev,size=128m,mode=1777']),
                 '-e', 'TRACKER_SPEC_REPO=', '-e', 'HOST=0.0.0.0', '-e', 'PORT=8080',
                 '-e', 'API_PORT=18731', '-e', 'PYTHONDONTWRITEBYTECODE=1',
                 *(['--user', '0'] if root else []), self.image)
        return name

    def state(self, name):
        return json.loads(self.run('inspect', name).stdout)[0]['State']

    def python(self, name, code, *, check=True):
        return self.run('exec', name, '/opt/venv/bin/python', '-c', code, check=check, timeout=10)

    def wait_live(self, name):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if not self.state(name)['Running']:
                raise RuntimeError(f'{name}: exited before livez')
            result = self.python(name, 'import urllib.request; '
                'urllib.request.urlopen("http://127.0.0.1:8080/livez", timeout=2).read()', check=False)
            if result.returncode == 0:
                return
            time.sleep(0.25)
        raise RuntimeError(f'{name}: livez deadline exceeded')

    def stop(self, name):
        self.run('stop', '--time', '20', name, timeout=30)
        status = self.state(name)
        if status['Running'] or status['ExitCode'] != 0:
            raise RuntimeError(f'{name}: SIGTERM did not exit cleanly: {status["ExitCode"]}')

    def assert_seeded(self, name):
        self.python(name, '''import json, urllib.request
base = 'http://127.0.0.1:8080'
def get(path):
    with urllib.request.urlopen(base + path, timeout=3) as response:
        return response.read()
assert json.loads(get('/readyz'))['status'] in ('ready', 'degraded')
assert json.loads(get('/api/v2/status'))['generation'] >= 1
assert len(json.loads(get('/api/v2/targets'))) == 3
export = json.loads(get('/api/v2/export'))
assert export['schema'] == 2
assert any(package['name'] == 'smoke-fixture' for package in export['packages'])
selected = json.loads(get('/api/v2/packages/smoke-fixture?include=version'))
assert set(selected['monitors']) == {'version'}
assert selected['monitors']['version']['data']['current'] == '1.2.3'
batch = json.loads(get('/api/v2/packages:batchGet?names=smoke-fixture&include=version'))
full = json.loads(get('/api/v2/packages?detail=full&per_page=20&include=version&q=smoke-fixture'))
for result in (batch, full):
    package = result['items'][0]
    assert package['name'] == 'smoke-fixture'
    assert set(package['monitors']) == {'version'}
    assert package['monitors']['version']['data']['current'] == '1.2.3'
assert json.loads(get('/api/v2/packages?search=observations&q=1.2.3'))['total'] >= 1
for path in ('/', '/packages/smoke-fixture'):
    body = get(path).decode()
    assert 'smoke-fixture' in body and '1.2.3' in body
''')

    def negative(self, mode, *, root=False):
        name = self.start(mode, self.fixture(mode), root=root)
        self.expect_preflight_failure(name, mode)

    def expect_preflight_failure(self, name, mode):
        deadline = time.monotonic() + 30
        while self.state(name)['Running'] and time.monotonic() < deadline:
            time.sleep(0.25)
        status = self.state(name)
        logs = self.run('logs', name)
        if status['Running'] or status['ExitCode'] != 2 or 'runtime preflight failed:' not in logs.stdout + logs.stderr:
            raise RuntimeError(f'{mode}: expected preflight exit 2')
        print(f'PASS {mode}: preflight exit 2', flush=True)

    def migration(self):
        volumes = self.fixture('legacy')
        helper = self.prefix + '-migrate'
        self.containers.append(helper)
        self.run('run', '--rm', '--name', helper, '--network', 'none', *self.mapping,
                 '--read-only', '--cap-drop=all', '--security-opt=no-new-privileges',
                 '-v', f'{volumes[0]}:/config:ro,nocopy',
                 '-v', f'{volumes[1]}:/data:rw,nocopy',
                 '--entrypoint', '/opt/venv/bin/python', self.image,
                 '/app/deploy/migrate-state.py', '--db', '/data/state/tracker.sqlite3',
                 '--backup', '/data/before.sqlite3')
        self.containers.remove(helper)
        name = self.start('migrated', volumes)
        self.wait_live(name)
        self.assert_seeded(name)
        self.python(name, '''from tracker import state
from pathlib import Path
backup = Path('/data/before.sqlite3')
assert backup.is_file()
assert state.read(backup)['sources']['smoke-fixture']['version'] == '1.2.3'
assert state.read('/data/state/tracker.sqlite3')['sources']['smoke-fixture']['version'] == '1.2.3'
''')
        self.stop(name)
        print('PASS migration: legacy data backed up, migrated and served through the real entrypoint', flush=True)

    def check(self):
        info = json.loads(self.run('image', 'inspect', self.image).stdout)[0]
        if info['Config']['User'] != '10001:10001':
            raise RuntimeError('image default USER must be 10001:10001')
        cold = self.start('cold', self.fixture('cold'))
        self.wait_live(cold)
        labels = info['Config']['Labels']
        expected = {key: labels.get('org.opencontainers.image.' + key) for key in ('version', 'revision')}
        self.python(cold, f'''import json, urllib.request
def get(path):
    with urllib.request.urlopen('http://127.0.0.1:8080' + path, timeout=3) as response:
        return json.load(response)
identity = get('/api/v2/version')
assert identity['version'] == get('/openapi.json')['info']['version']
expected = {expected!r}
if expected['version'] not in (None, 'development'):
    assert identity['version'] == expected['version']
assert identity['source_revision'] == (expected['revision'] or None)
''')
        self.stop(cold)
        print('PASS cold: livez, real native preflight, SIGTERM exit 0', flush=True)
        volumes = self.fixture('seeded')
        name = self.start('seeded', volumes)
        self.wait_live(name)
        self.assert_seeded(name)
        duplicate = self.start('duplicate', volumes)
        self.expect_preflight_failure(duplicate, 'duplicate data owner')
        self.assert_seeded(name)
        ephemeral = self.start('ephemeral', self.fixture('cold'), persistent=False)
        self.expect_preflight_failure(ephemeral, 'ephemeral data mount')
        # Orphaned Git/RPM helpers must not accumulate against RLIMIT_NPROC.
        # Exercise the image's real PID 1, rather than a mocked waitpid loop.
        result = self.python(name, '''import os, json, time
children = []
for _ in range(8):
    parent = os.fork()
    if parent == 0:
        child = os.fork()
        if child == 0:
            time.sleep(0.1)
            os._exit(0)
        print(child, flush=True)
        os._exit(0)
    os.waitpid(parent, 0)
''')
        pids = [int(line) for line in result.stdout.splitlines()]
        self.python(name, f'''from pathlib import Path
import time
deadline = time.monotonic() + 3
while any(Path('/proc', str(pid)).exists() for pid in {pids!r}):
    assert time.monotonic() < deadline, 'PID 1 did not reap orphaned helpers'
    time.sleep(0.05)
''')
        print('PASS init: orphaned helpers reaped', flush=True)
        self.python(name, '''import os, sys, importlib.util
from pathlib import Path
assert os.geteuid() == 10001
assert sys.version_info >= (3, 14)
for module in ('pytest', 'hypothesis'):
    assert importlib.util.find_spec(module) is None, module + ' leaked into runtime'
for root in ('/config', '/app'):
    try:
        Path(root, '.smoke-write').write_text('no')
    except OSError:
        pass
    else:
        raise AssertionError(root + ' unexpectedly writable')
p = Path('/data/.smoke-write'); p.write_text('yes'); p.unlink()
''')
        self.python(name, '''import subprocess, sys
sys.path.insert(0, '/app/backend')
from tracker import state
subprocess.run([sys.executable, '/app/deploy/backup-snapshot.py', '--db', '/data/state/tracker.sqlite3',
                '--output', '/data/smoke-backup.sqlite3'], check=True)
snapshot = state.read('/data/smoke-backup.sqlite3')
assert snapshot['sources']['smoke-fixture']['version'] == '1.2.3'
''')
        self.stop(name)
        restarted = self.start('recreated', volumes)
        self.wait_live(restarted)
        self.assert_seeded(restarted)
        self.stop(restarted)
        print('PASS seeded: HTTP list/detail/status/targets/export, UID, read-only config/app, writable data, backup, persistence, SIGTERM', flush=True)
        recovered = self.start('hot-journal', self.fixture('hot-journal'))
        self.wait_live(recovered)
        self.assert_seeded(recovered)
        self.python(recovered, '''import sys
sys.path.insert(0, '/app/backend')
from tracker import state
snapshot = state.read('/data/state/tracker.sqlite3')
assert 'uncommitted' not in snapshot
assert snapshot['generation'] < 999999
''')
        self.stop(recovered)
        print('PASS hot-journal: real interrupted transaction recovered before startup; committed data retained', flush=True)
        self.negative('invalid')
        self.negative('unwritable')
        self.negative('root', root=True)
        self.migration()

    def cleanup(self, failed):
        for name in self.containers:
            if failed:
                result = self.run('logs', name, check=False)
                print(f'--- {name} ---\n{result.stdout}{result.stderr}', file=sys.stderr)
            self.run('rm', '-f', name, check=False)
        for name in self.volumes:
            self.run('volume', 'rm', name, check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image')
    args = parser.parse_args()
    engine = os.environ.get('CONTAINER_ENGINE', 'podman')
    if engine not in ('docker', 'podman'):
        parser.error('CONTAINER_ENGINE must be docker or podman')
    smoke = None
    failed = True
    try:
        smoke = Smoke(engine, args.image)
        smoke.check()
        failed = False
        return 0
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        print(f'smoke failed: {error}', file=sys.stderr)
        return 1
    finally:
        if smoke:
            smoke.cleanup(failed)


if __name__ == '__main__':
    raise SystemExit(main())
