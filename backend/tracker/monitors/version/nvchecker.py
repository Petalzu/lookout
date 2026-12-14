"""Only the documented nvchecker CLI/JSON interface. Candidate ordering remains native."""
import json
import os
import re
import selectors
import signal
import subprocess
import tempfile
import time
import tomllib
from contextlib import contextmanager, suppress
from pathlib import Path

import tomlkit

from tracker.config import public_source, require_unchanged, track_fingerprint
from tracker.monitors.schedule import Schedule
from tracker.monitors.source import release as source_release
from tracker.monitors.version import rules as version_rules
from tracker.state import failure, success

# The snapshot is tens of MiB: publish the first completion immediately, then
# coalesce bursts instead of rewriting it for every small group of events.
_PUBLISH_INTERVAL_SECONDS = 5.0


def polling(config):
    # The cheap heartbeat selects due tracks; it does not query every provider.
    return Schedule(60, 60, 300)


def refresh(config):
    return Schedule(config['collector'].get('nvchecker_interval_seconds', 21600), 300, 3600)


def due_names(config, snapshot, now):
    options = track_fingerprint(config.get('native_options', {}))
    if snapshot.get('components', {}).get('nvchecker', {}).get('options_fingerprint') != options:
        return list(config['native'])
    policy = refresh(config)
    changed, selected = [], []
    for name, rule in config['native'].items():
        old = snapshot.get('tracks', {}).get(name, {})
        fingerprint = track_fingerprint(rule)
        previous = {**old, 'fingerprint': old.get('configuration_fingerprint'),
                    'status': 'error' if old.get('error') else 'ok'}
        if previous['fingerprint'] != fingerprint:
            changed.append(name)
        elif policy.due(previous, fingerprint, now):
            selected.append(name)
    # Native workers group and concurrently schedule entries, so TOML order is
    # not a priority queue. Isolate new/edited rules from a slow periodic sweep.
    # Even a failed attempt records its rule fingerprint: the next heartbeat
    # resumes ordinary work and failed rules retain their normal retry backoff.
    return sorted(changed or selected, key=lambda name: (snapshot.get('tracks', {}).get(name, {}).get('attempted_at') or '', name))


def _event_error(item):
    """Fixed public categories only: provider exception text can contain secrets."""
    detail = str(item.get('error', '')).lower()
    if 'rate limited' in detail or str(item.get('event', '')).startswith('rate limited'):
        return 'nvchecker rate limited'
    if 'timed out' in detail or 'timeouterror' in detail:
        return 'nvchecker request timeout'
    status = re.search(r'\bhttp ([45][0-9]{2})\b', detail)
    if status:
        return 'nvchecker HTTP ' + status.group(1)
    if 'no version returned' in detail or item.get('event') == 'version string not found.':
        return 'nvchecker no matching version'
    return 'nvchecker reported no usable result'


def import_events(stdout, native, previous, now, command_error=None):
    versions, errors, revisions = {}, {}, {}
    malformed = False
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError()
        except (ValueError, TypeError):
            malformed = True
            continue
        name = item.get('name')
        if name not in native:
            continue
        event = item.get('event')
        if item.get('level') == 'error' or event == 'no-result':
            classified = _event_error(item)
            if classified != 'nvchecker reported no usable result' or name not in errors:
                errors[name] = classified
        elif event in ('updated', 'up-to-date'):
            v = item.get('version')
            if isinstance(v, str) and v and len(v) <= 200 and '\n' not in v:
                versions[name] = v
                rich = item.get('rich_result') or {}
                revision = (rich.get('revision') or item.get('revision')) if isinstance(rich, dict) else None
                if source_release.commit_hash(revision):
                    committed_at = rich.get('revision_creation_time')
                    # The installed Gitea provider returns its committer date as
                    # version, but omits the equivalent RichResult timestamp.
                    if (native[name].get('source') == 'gitea'
                            and source_release.tracks_commits(native[name]) and not committed_at):
                        committed_at = v
                    revisions[name] = dict(revision=revision, revision_creation_time=source_release.revision_time(
                        committed_at))
            else:
                errors[name] = 'invalid nvchecker version'
    result: dict[str, dict] = {}
    for name, entry in native.items():
        old: dict = previous.get(name, {})
        fingerprint = track_fingerprint(entry)
        if old and old.get('configuration_fingerprint') != fingerprint:
            # Do not relabel a result from another source/branch after a config edit.
            old = {'previous_configuration': {k: old[k] for k in ('version', 'source', 'fetched_at') if k in old}}
        if name in versions and name not in errors:
            # Equal timestamps need not identify equal commits. If a native
            # event omits RichResult, do not relabel old metadata as fresh.
            metadata = {key: None for key in ('revision', 'revision_creation_time') if key in old}
            metadata.update(revisions.get(name, {}))
            result[name] = success(old, {'version': versions[name], 'source': public_source(entry),
                'source_checked_at': None, **metadata}, now)
        else:
            result[name] = failure(old, errors.get(name) or command_error or 'nvchecker did not report this track', now)
            result[name]['source'] = public_source(entry)
        result[name]['failures'] = old.get('failures', 0) + 1 if result[name].get('error') else 0
        result[name]['configuration_fingerprint'] = fingerprint
        result[name]['reported_at'] = now if name in versions or name in errors else old.get('reported_at')
    component_error = command_error or ('invalid nvchecker JSON log' if malformed else None)
    return result, component_error

def selected_names(config, tracks):
    """Validate before taking locks, invoking the checker, or writing a snapshot."""
    if tracks is None:
        return None
    if not tracks or any(not isinstance(name, str) or not name or name not in config['native'] for name in tracks):
        raise ValueError('tracks must be nonempty configured names')
    return list(dict.fromkeys(tracks))


def dump_config(tables):
    """Serialize native input only when the production TOML reader agrees.

    TOML Kit may support newer syntax than Python's tomllib (also used by
    nvchecker). Validate before creating a candidate or invoking the checker.
    """
    document = tomlkit.document()
    for name, fields in tables.items():
        table = tomlkit.inline_table()
        table.update(fields)
        document[name] = table
    text = tomlkit.dumps(document)
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ValueError('generated configuration is not supported by the TOML reader') from error
    if not version_rules.same_values(parsed, tables):
        raise ValueError('generated configuration differs from the requested native rules')
    return text


@contextmanager
def command_config(config, names):
    path = Path(config['nvpath'])
    if 'input_hashes' in config:
        require_unchanged(config)
    elif version_rules.digest(path) != config['nv_digest']:
        raise ValueError('upstream configuration changed before collection')
    tracks = {name: config['native'][name] for name in (config['native'] if names is None else names)}
    token = (os.environ.get('LOOKOUT_GITHUB_TOKEN')
             if any(rule.get('source') == 'github' and rule.get('host', 'github.com') == 'github.com'
                    for rule in tracks.values()) else None)
    generated = (names is not None or config.get('version_overrides_path')
                 or config.get('collector', {}).get('exclude_tracks'))
    if not token and not generated:
        yield config['nvpath']
        return
    # nvchecker 2.22 --entry accepts just ONE name; it has no --include list.
    options = dict(config['native_options'] if 'native_options' in config
                   else tomllib.loads(path.read_text()).get('__config__', {}))
    keyfile = None
    if options.get('keyfile'):
        owner = Path(config.get('native_options_path', path)).parent
        keyfile = owner / os.path.expandvars(os.path.expanduser(options['keyfile']))
        options['keyfile'] = str(keyfile)
    credentials = None
    if token:
        try:
            if keyfile:
                with keyfile.open('rb') as source:
                    keys = tomllib.load(source)
            else:
                keys = {}
            if not isinstance(keys.setdefault('keys', {}), dict):
                raise ValueError('expected a keys table')
        except (OSError, ValueError):
            raise ValueError('nvchecker credential file is unreadable or invalid') from None
        if not {'github.com', 'github'} & keys['keys'].keys():
            # nvchecker treats the legacy 'github' key as a fallback for any host.
            keys['keys']['github.com'] = token
            credentials = tomlkit.dumps(keys)
    if not generated and credentials is None:
        yield config['nvpath']
        return

    # The tracker owns observation state; generated input must not touch native version files.
    options.pop('oldver', None)
    options.pop('newver', None)
    with tempfile.TemporaryDirectory(prefix='tracker-nv-selected-') as directory:
        if credentials is not None:
            private = Path(directory) / 'keys.toml'
            with os.fdopen(os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as output:
                output.write(credentials)
            options['keyfile'] = str(private)
        selected = Path(directory) / 'nvchecker.toml'
        selected.write_text(dump_config({'__config__': options, **tracks}))
        yield str(selected)


def stream_command(command, timeout, native, previous, now, on_results=None):
    """Run the bounded native command, optionally publishing early JSON results.

    One native process/concurrency budget, bounded logs, no extra provider queue.
    Partial publication cannot claim a successful full batch. Final import keeps
    the exact existing failure/timeout semantics, including unreported tracks.
    """
    lines, pending = [], {}
    buffer = b''
    total = 0
    error = None
    deadline = time.monotonic() + timeout
    flushed = time.monotonic() - _PUBLISH_INTERVAL_SECONDS
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=True)
    def line(value):
        text = value.decode(errors='replace')
        lines.append(text)
        if on_results is None:
            return
        try:
            event = json.loads(text)
            name = event.get('name')
            if name in native and event.get('event') in ('updated', 'up-to-date'):
                facts, _ = import_events(text, {name: native[name]}, previous, now)
                if not facts[name].get('error'):
                    pending.update(facts)
        except (ValueError, AttributeError, TypeError):
            pass  # final import reports malformed native output
    try:
        with selectors.DefaultSelector() as selector:
            assert process.stdout is not None
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    error = 'nvchecker timeout'
                    break
                for key, _ in selector.select(min(0.5, remaining)):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    else:
                        total += len(chunk)
                        buffer += chunk
                        if total > 16*1024*1024 or len(buffer) > 1024*1024:
                            error = 'nvchecker output limit exceeded'
                            break
                        while b'\n' in buffer:
                            value, buffer = buffer.split(b'\n', 1)
                            line(value)
                if error:
                    break
                if on_results is not None and pending and time.monotonic()-flushed >= _PUBLISH_INTERVAL_SECONDS:
                    on_results(dict(pending))
                    pending.clear()
                    flushed = time.monotonic()
        if buffer and not error:
            line(buffer)
        if pending and on_results is not None:
            on_results(dict(pending))
        if not error:
            try:
                code = process.wait(timeout=max(0.01, deadline-time.monotonic()))
                error = f'nvchecker exited {code}' if code else None
            except subprocess.TimeoutExpired:
                error = 'nvchecker timeout'
    finally:
        # A timeout or rejected publication must not leave native helper children.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        if process.stdout is not None:
            process.stdout.close()
    return import_events('\n'.join(lines), native, previous, now, error)


def run(config, previous, now, tracks=None, on_results=None):
    names = selected_names(config, tracks)
    native = config['native'] if names is None else {name: config['native'][name] for name in names}
    if not native:
        return {}, None
    command_names = list(native) if on_results is not None and names is None else names
    try:
        with command_config(config, command_names) as path:
            command = ['nvchecker', '--logger=json', '--json-log-fd=1', '--tries', '3', '-c', path]
            return stream_command(command, config['collector'].get('nvchecker_timeout_seconds', 180),
                                  native, previous, now, on_results)
    except OSError:
        return import_events('', native, previous, now, 'nvchecker executable unavailable')
