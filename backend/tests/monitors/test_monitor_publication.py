"""A heartbeat publishes invalidations and new results, not redundant final reads."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
import tomlkit

from tracker import config as cfg, state
from tracker.monitors import registry as monitor_registry, runner as monitor
from tracker.providers.client import IO


@pytest.fixture
def collection(config, snapshot, tmp_path, monkeypatch):
    checked = Mock(return_value={'status': 'ok', 'findings': [], 'note': None})
    adapter = SimpleNamespace(VERSION=1, TITLE='Fixture', HOSTS=set(),
                              inputs=lambda *args: {}, check=checked)
    monkeypatch.setitem(monitor_registry.REGISTRY, 'fixture', adapter)
    config['monitors'] = {'enabled': ['fixture'], 'workers': 1}
    path = tmp_path / 'tracker.toml'
    native = tmp_path / 'nvchecker.toml'
    native.write_text(tomlkit.dumps(config['native']))
    raw = {key: config[key] for key in ('obs', 'targets', 'collector', 'monitors')}
    raw['packages_config'] = 'packages.toml'
    (tmp_path / 'packages.toml').write_text(tomlkit.dumps(config['packages']))
    path.write_text(tomlkit.dumps(raw))
    loaded = cfg.load(path)
    snapshot['sources'] = {name: snapshot['sources'][name] for name in ('binutils', 'foo3')}
    db = tmp_path / 'snapshot.db'
    # Use one deterministic coalescing window, independent of worker completion order.
    monkeypatch.setattr(monitor, 'time', SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(cfg, 'load', lambda *args: pytest.fail('publication must not parse TOML again'))
    io = SimpleNamespace(for_hosts=lambda *args, **kwargs: None)
    return SimpleNamespace(config=loaded, path=path, db=db, snapshot=snapshot,
                           adapter=adapter, checked=checked, io=io)


def run(fixture):
    return monitor.collect(fixture.config, fixture.path, fixture.db, io=fixture.io)


def one_package(fixture):
    fixture.snapshot['sources'].pop('foo3')
    state.commit(fixture.db, fixture.snapshot, previous=state.read_cached(fixture.db))


def test_single_completed_result_has_no_duplicate_final_publish(collection):
    one_package(collection)
    with patch.object(cfg, 'require_unchanged', wraps=cfg.require_unchanged) as guards, \
         patch.object(state, 'read_cached', wraps=state.read_cached) as reads, \
         patch.object(state, 'commit_monitors', wraps=state.commit_monitors) as writes:
        result = run(collection)
    assert guards.call_count == 2  # Initial invalidation and completed result.
    assert reads.call_count == 3  # Initial snapshot plus one read per publication.
    assert writes.call_count == 2
    assert collection.checked.call_count == 1
    assert result['monitors']['binutils']['fixture']['status'] == 'ok'
    assert state.read(collection.db) == result


def test_cache_failure_still_publishes_successful_monitor_observation(collection, tmp_path):
    one_package(collection)
    cache = tmp_path / 'cache'
    cache.write_text('not a directory')
    collection.adapter.HOSTS = {'example.org'}
    def check(subject, inputs, io):
        assert io.json('GET', 'https://example.org/release') == {'fresh': True}
        return {'status': 'ok', 'findings': [], 'note': None}
    collection.adapter.check = check
    with httpx.Client(transport=httpx.MockTransport(lambda request:
            httpx.Response(200, json={'fresh': True}))) as client:
        collection.io = IO(cache, client=client)
        result = run(collection)
    fact = result['monitors']['binutils']['fixture']
    assert fact['status'] == 'ok' and fact['error'] is None
    assert fact['checked_at'] and fact['failures'] == 0
    assert state.read(collection.db) == result


def test_last_result_in_coalescing_window_is_flushed(collection):
    state.commit(collection.db, collection.snapshot, previous=state.read_cached(collection.db))
    with patch.object(cfg, 'require_unchanged', wraps=cfg.require_unchanged) as guards, \
         patch.object(state, 'read_cached', wraps=state.read_cached) as reads, \
         patch.object(state, 'commit_monitors', wraps=state.commit_monitors) as writes:
        result = run(collection)
    assert guards.call_count == 3  # Initial, first completion, final dirty batch.
    assert reads.call_count == 4
    assert writes.call_count == 3
    assert collection.checked.call_count == 2
    assert all(values['fixture']['status'] == 'ok' for values in result['monitors'].values())
    assert state.read(collection.db) == result


def test_idle_heartbeat_revalidates_once_without_writing_or_opening_pool(collection, monkeypatch):
    one_package(collection)
    initial = run(collection)
    monkeypatch.setattr(monitor, 'ThreadPoolExecutor', lambda **kwargs: pytest.fail('no work to submit'))
    with patch.object(cfg, 'require_unchanged', wraps=cfg.require_unchanged) as guards, \
         patch.object(state, 'read_cached', wraps=state.read_cached) as reads, \
         patch.object(state, 'commit_monitors', wraps=state.commit_monitors) as writes:
        result = run(collection)
    assert result == initial
    assert guards.call_count == 1 and reads.call_count == 2
    assert writes.call_count == 0 and collection.checked.call_count == 1


def test_no_jobs_still_publishes_catalog_input_invalidation_and_recovery(collection):
    one_package(collection)
    initial = run(collection)
    collection.adapter.TITLE = 'Renamed fixture'
    with patch.object(state, 'commit_monitors', wraps=state.commit_monitors) as writes:
        renamed = run(collection)
    assert writes.call_count == 1
    assert renamed['monitor_catalog']['fixture']['title'] == 'Renamed fixture'
    assert renamed['monitors'] == initial['monitors']

    renamed['sources']['binutils']['error'] = 'observation unavailable'
    state.commit(collection.db, renamed, previous=state.read_cached(collection.db))
    with patch.object(state, 'commit_monitors', wraps=state.commit_monitors) as writes:
        blocked = run(collection)
    assert writes.call_count == 1
    assert blocked['monitors']['binutils']['fixture']['input_status'] == 'unsupported'
    blocked['sources']['binutils']['error'] = None
    state.commit(collection.db, blocked, previous=state.read_cached(collection.db))
    with patch.object(state, 'commit_monitors', wraps=state.commit_monitors) as writes:
        recovered = run(collection)
    assert writes.call_count == 1
    assert recovered['monitors']['binutils']['fixture']['input_status'] == 'pending'
    assert recovered['monitors']['binutils']['fixture']['checked_at'] == initial['monitors']['binutils']['fixture']['checked_at']
    assert collection.checked.call_count == 1


@pytest.mark.parametrize('changed_file', ['tracker', 'native'])
def test_completed_result_checks_exact_config_bytes(collection, changed_file):
    one_package(collection)

    def change(*args):
        path = collection.path if changed_file == 'tracker' else Path(collection.config['nvpath'])
        path.write_text(path.read_text() + '\n# changed during provider request\n')
        return {'status': 'ok', 'findings': [], 'note': None}

    collection.adapter.check = change
    with pytest.raises(ValueError, match='configuration changed'):
        run(collection)
    assert state.read(collection.db)['monitors']['binutils']['fixture']['status'] == 'pending'


def test_config_drift_while_waiting_for_writer_lock_cannot_publish(collection, monkeypatch):
    one_package(collection)
    initial = run(collection)
    waiting = Event()
    flock = state.fcntl.flock

    def observed_flock(fd, operation):
        try:
            return flock(fd, operation)
        except BlockingIOError:
            waiting.set()
            raise

    monkeypatch.setattr(state.fcntl, 'flock', observed_flock)
    # Force a catalog-only write on an otherwise idle heartbeat, not provider IO.
    collection.adapter.TITLE = 'Changed fixture title'
    with ThreadPoolExecutor(max_workers=1) as pool:
        with state.writer_lock(collection.db):
            pending = pool.submit(run, collection)
            assert waiting.wait(3), 'monitor did not reach the database writer lock'
            assert not pending.done()
            collection.path.write_text(collection.path.read_text() + '\n# changed while waiting\n')
        with pytest.raises(ValueError, match='configuration changed'):
            pending.result(timeout=5)
    assert state.read(collection.db) == initial
    assert collection.checked.call_count == 1


@pytest.mark.parametrize('change', ['scope', 'input'])
def test_completed_result_revalidates_source_scope_and_inputs(collection, change):
    one_package(collection)

    def check(*args):
        latest = state.read(collection.db)
        if change == 'scope':
            latest['obs']['project'] = 'another-project'
        else:
            latest['sources']['binutils']['version'] = '9.0'
        state.commit(collection.db, latest, previous=state.read_cached(collection.db))
        return {'status': 'ok', 'findings': [], 'note': None}

    collection.adapter.check = check
    if change == 'scope':
        with pytest.raises(ValueError, match='scope changed'):
            run(collection)
        result = state.read(collection.db)
    else:
        result = run(collection)
        assert result['monitors']['binutils']['fixture']['subject']['version'] == '9.0'
    assert result['monitors']['binutils']['fixture']['status'] == 'pending'
    assert not result['monitors']['binutils']['fixture'].get('checked_at')


def test_recovered_input_waits_as_pending(collection):
    collection.config['monitors']['batch_size'] = 1
    for name in collection.snapshot['sources']:
        proposed = monitor.plan(collection.config, collection.snapshot, name, 'fixture')
        collection.snapshot.setdefault('monitors', {})[name] = {'fixture': {
            **proposed, 'status': 'unsupported', 'input_status': 'unsupported',
            'note': 'Current source version/revision is not established.'}}
    state.commit(collection.db, collection.snapshot, previous=state.read_cached(collection.db))
    result = monitor.collect(collection.config, collection.path, collection.db, io=collection.io)
    facts = [providers['fixture'] for providers in result['monitors'].values()]
    assert sorted(fact['status'] for fact in facts) == ['ok', 'pending']
    assert all(fact.get('note') != 'Current source version/revision is not established.' for fact in facts)

def test_status_reports_batch_backlog_and_published_evidence(collection):
    from tracker.readmodel.cache import ProjectionCache

    collection.config['monitors']['batch_size'] = 1
    state.commit(collection.db, collection.snapshot)
    run(collection)
    cache = ProjectionCache(collection.db)
    cache.refresh()
    counts = cache.read_status()['monitor_refresh']['providers']['fixture']
    assert counts == {'due': 2, 'selected': 1, 'completed': 1, 'fresh': 1,
                      'failed_or_partial': 0, 'discarded': 0, 'oldest_deadline': None}


def test_prepare_failure_does_not_block_other_providers(collection, monkeypatch):
    one_package(collection)
    passing = SimpleNamespace(VERSION=1, TITLE='Other', HOSTS=set(),
                              inputs=lambda *args: {}, check=collection.checked)
    monkeypatch.setitem(monitor_registry.REGISTRY, 'other', passing)
    collection.config['monitors']['enabled'].append('other')

    def broken(*args):
        raise ValueError('invalid batch')
    collection.adapter.prepare = broken
    result = run(collection)
    providers = result['monitors']['binutils']
    assert providers['fixture']['status'] == 'error'
    assert providers['other']['status'] == 'ok'
    counts = result['monitor_refresh']['providers']
    assert counts['fixture']['failed_or_partial'] == 1
    assert counts['other']['fresh'] == 1


def test_slow_nvd_does_not_delay_another_monitor_publication(collection, monkeypatch):
    from tracker.monitors.security import monitor as security

    one_package(collection)
    collection.config['monitors']['workers'] = 2
    collection.config['monitors']['enabled'].append('slow_security')
    started, release, published = Event(), Event(), Event()
    def nvd_check(*args):
        started.set()
        assert release.wait(4)
        return {'status': 'ok', 'findings': [], 'note': None}
    adapter = SimpleNamespace(VERSION=1, TITLE='Security', HOSTS=set(),
        inputs=lambda *args: {'vendor': 'fixture'}, prepare=security.prepare, check=nvd_check)
    monkeypatch.setitem(monitor_registry.REGISTRY, 'slow_security', adapter)
    commit = state.commit_monitors
    def record(db, fields, **kwargs):
        snapshot = commit(db, fields, **kwargs)
        facts = snapshot.get('monitors', {}).get('binutils', {})
        if facts.get('fixture', {}).get('status') == 'ok':
            published.set()
        return snapshot
    monkeypatch.setattr(state, 'commit_monitors', record)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run, collection)
        try:
            assert started.wait(2)
            assert published.wait(2)
            assert not future.done()
            assert state.read(collection.db)['monitors']['binutils']['slow_security']['status'] == 'pending'
        finally:
            release.set()
        assert future.result(timeout=4)['monitors']['binutils']['slow_security']['status'] == 'ok'
