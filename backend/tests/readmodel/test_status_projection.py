"""The status endpoint consumes prepared monitor facts, without per-request projection."""
from tests.helpers.query import conjunction, query_url
from collections import Counter
from copy import deepcopy

from fastapi.testclient import TestClient
import pytest

from tracker import api, state
from tracker.monitors import model as monitor_model
from tracker.readmodel import monitors as monitor_views, snapshot as view
from tracker.readmodel.packages import PackageList


def test_new_monitors_share_coverage_counts_with_their_filters():
    statuses = ['ok', 'unsupported', 'error', 'unsupported', 'provider-specific-state']
    rows = []
    for number, status in enumerate(statuses):
        module = monitor_views.Monitor('external-fixture', 'Fixture', 'evidence',
            lambda context, status=status: {'check': {'status': status}, 'dimensions': {}, 'data': {}})
        rows.append({'name': f'fixture-{number}', 'monitors': {module.id: module.read(None)}})
    index = PackageList(rows, [])
    counts = index.monitor_coverage()['external-fixture']
    assert counts == Counter(statuses)
    assert not set(counts).intersection(monitor_model.CHECK_GROUPS)
    for status, count in counts.items():
        selection = index.select(filters=conjunction({'buildsystem': '', 'maintenance': '', **{'build:' + target: value for target, value in ({}).items()}, 'check:' + 'external-fixture': status}), monitor='external-fixture', page=1, per_page=10)
        assert selection['total'] == count
    counts['ok'] = 99
    assert index.monitor_coverage()['external-fixture']['ok'] == 1


def test_indexed_coverage_and_status_preserve_the_published_response(snapshot, tmp_path, monkeypatch):
    db = tmp_path / 'status.db'
    snapshot['tracks']['binutils'].update(error='fixture timeout', source={'source': 'git', 'git': 'https://forge.example/repo'})
    state.commit(db, snapshot, previous=state.read_cached(db))
    app = api.create_app(db)
    cache = app.state.projection
    cache.refresh()
    snap, index, collection = cache.read()
    expected_coverage = {}
    for row in index.rows:
        for mid, module in row['monitors'].items():
            expected_coverage.setdefault(mid, Counter()).update([module['check']['status']])
    expected = {
        **collection, 'packages': len(index.rows),
        'source_versions': sum(bool(row['monitors']['source']['data']['version']) for row in index.rows),
        'tracked_packages': sum(bool(row['monitors']['version']['data']['track']) for row in index.rows),
        'components': snap['components'], 'monitor_coverage': expected_coverage, 'monitor_refresh': None,
        'failure_groups': index.failure_groups(),
        'upstream_freshness': view.upstream_freshness(snap),
        'upstream_failures': [{'provider': 'forge.example', 'error': 'fixture timeout', 'count': 1, 'packages': ['binutils']}],
    }
    original = deepcopy(index.rows)
    # Existing, separately checked transforms are forbidden on the request path.
    monkeypatch.setattr(view, 'project_monitors', lambda *args: pytest.fail('request must not reproject'))
    monkeypatch.setattr(state, 'read', lambda *args: pytest.fail('request must not read SQLite'))
    client = TestClient(app)
    for _ in range(3):
        response = client.get('/api/v2/status')
        assert response.status_code == 200
        assert response.json() == expected
    assert index.rows == original
    assert index.monitor_coverage() == expected_coverage


def test_status_and_facets_switch_to_the_same_new_generation(snapshot, tmp_path):
    db = tmp_path / 'status.db'
    state.commit(db, snapshot, previous=state.read_cached(db))
    app = api.create_app(db)
    cache = app.state.projection
    cache.refresh()
    client = TestClient(app)
    old = client.get('/api/v2/status').json()
    old_index = cache.read()[1]
    changed = deepcopy(snapshot)
    changed['tracks']['binutils']['error'] = 'fixture timeout'
    changed['generation'] += 1
    state.commit(db, changed, previous=state.read_cached(db))
    # Committing storage alone cannot publish a half-updated read model.
    assert client.get('/api/v2/status').json() == old
    cache.refresh()
    updated = client.get('/api/v2/status').json()
    assert updated['generation'] == old['generation'] + 1
    assert updated['monitor_coverage']['version']['error'] == 1
    listing = client.get(query_url('/api/v2/packages', {'check:version': 'error'}, monitor='version', section='coverage')).json()
    assert listing['total'] == updated['monitor_coverage']['version']['error']
    assert [row['name'] for row in listing['items']] == ['binutils']
    assert old_index.monitor_coverage() == old['monitor_coverage']


def test_initial_component_snapshot_serves_empty_data_without_claiming_ready(tmp_path):
    db = tmp_path / 'initial.db'
    snapshot = state.empty()
    snapshot['generation'] = 1
    state.commit(db, snapshot, previous=state.read_cached(db))
    app = api.create_app(db)
    app.state.projection.refresh()
    client = TestClient(app)
    assert client.get('/readyz').json()['status'] == 'degraded'
    for path in ['/api/v2/packages', '/api/v2/export']:
        response = client.get(path)
        assert response.status_code == 200
        assert response.json()['targets'] == []


def test_shared_errors_count_packages_once():
    adapter = monitor_views.Monitor('github', 'Activity', 'activity',
        lambda _: {'check': {'status': 'error', 'error': 'cooldown', 'failures': ['cooldown']}, 'dimensions': {}})
    rows = [{'name': f'pkg-{n}', 'monitors': {'github': adapter.read(None)}} for n in range(3)]
    index = PackageList(rows, [])
    assert index.failure_groups() == [{'monitor': 'github', 'error': 'cooldown', 'packages': 3}]
    from tracker.presentation.status import data_status
    from tests.helpers.query import filter_in

    status = data_status({'packages': 3}, index.monitor_coverage(), [adapter.describe()], index.failure_groups())
    assert status.table is not None
    link = status.table.rows[0].cells[1].lines[-1][0]
    assert link.text == '3 · cooldown' and link.href and 'section=coverage' in link.href
    assert index.select(filters=filter_in(link.href))['total'] == 3
    assert index.select(filters=conjunction({'failure:github': ['different']}))['total'] == 0

def test_status_distinguishes_recent_upstream_success_from_complete_coverage(snapshot, tmp_path):
    from tracker import state
    from tracker.api import create_app
    from tests.conftest import ProjectedClient

    snapshot['native_ids'] = ['widget@3', 'widget@4', 'not-yet-observed']
    snapshot['tracks']['widget@3']['fetched_at'] = '2026-01-01T09:00:00+00:00'
    snapshot['tracks']['widget@4']['fetched_at'] = '2026-01-01T12:00:00+00:00'
    snapshot['tracks']['removed'] = {'fetched_at': '2026-01-01T13:00:00+00:00'}
    snapshot['components']['nvchecker'] = {'attempted_at': '2026-01-01T14:00:00+00:00'}
    db = tmp_path / 'snapshot.sqlite3'
    state.commit(db, snapshot)
    result = ProjectedClient(create_app(db)).get('/api/v2/status').json()
    assert result['upstream_updated_at'] is None
    assert result['upstream_freshness'] == {
        'last_success_at': '2026-01-01T12:00:00+00:00',
        'tracks_with_success': 2, 'tracks_without_success': 1,
    }
