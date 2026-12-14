
import pytest

from tests.helpers.query import query_url
from tests.conftest import ProjectedClient
from tracker import state
from tracker.api import create_app

def client(tmp_path,snapshot):
    db=tmp_path/'test.sqlite3';state.commit(db,snapshot, previous=state.read_cached(db))
    return ProjectedClient(create_app(db)),db

def test_list_filters_counts_pagination(tmp_path,snapshot):
    c,_=client(tmp_path,snapshot)
    d=c.get('/api/v2/packages').json()
    assert d['total']==5 and d['counts']=={'all':5,'updates':2,'problems':1,'attention':2,'untracked':2}
    assert [r['name'] for r in d['items']]==['binutils','foo3','foo4','unknown','untracked']
    assert c.get(query_url('/api/v2/packages', {'view': 'updates'}, q='BIN')).json()['items'][0]['name']=='binutils'
    assert c.get('/api/v2/packages?q=no-match').json()['total']==0
    assert c.get('/api/v2/packages?per_page=2&page=2').json()['items'][0]['name']=='foo4'
    assert c.get('/api/v2/packages?per_page=2&page=999').json()['page']==3

def test_get_has_no_external_effect(tmp_path,snapshot,monkeypatch):
    c,db=client(tmp_path,snapshot)
    import subprocess
    import httpx
    def forbidden(*a,**k):raise AssertionError('GET attempted collection')
    monkeypatch.setattr(subprocess,'run',forbidden)
    monkeypatch.setattr(httpx.Client,'request',forbidden)
    before=state.read(db)
    # Keep the in-process ASGI transport available while production HTTP requests are forbidden.
    for path in ['/api/v2/packages','/api/v2/status','/api/v2/targets','/api/v2/tracks/widget@3']:
        request=c.build_request('GET',path)
        assert c.send(request).status_code==200
    assert state.read(db)==before

def test_unknown_vs_absent_and_read_only(tmp_path,snapshot):
    c,_=client(tmp_path,snapshot)
    assert c.get('/api/v2/packages/nope').status_code==404
    assert c.get('/api/v2/packages/unknown').json()['monitors']['version']['data']['relation']=='unknown'
    assert c.get('/api/v2/tracks/missing').status_code==404
    assert c.post('/api/v2/packages').status_code==405
    for query in ['page=0','per_page=201','view=bogus','q='+'x'*101]:
        assert c.get('/api/v2/packages?'+query).status_code==422

def test_schema_export_and_no_secret_config(tmp_path,snapshot):
    c,_=client(tmp_path,snapshot)
    schema = c.get('/openapi.json').json()
    assert '/api/v2/packages' in schema['paths']
    assert schema['info']['title'] == 'openRuyi Lookout'
    export=c.get('/api/v2/export')
    assert len(export.json()['packages'])==5
    assert 'attachment;' in export.headers['content-disposition']
    assert c.get('/docs').status_code==404 # no external Swagger CDN

def test_no_snapshot_is_not_empty_success(tmp_path):
    c=ProjectedClient(create_app(tmp_path/'absent.db'))
    assert c.get('/healthz').status_code==200
    assert c.get('/readyz').status_code==503
    assert c.get('/api/v2/packages').status_code==503

@pytest.mark.parametrize('revision', [None, 'a' * 40, 'not-a-commit'])
def test_build_identity_does_not_need_snapshot(tmp_path, monkeypatch, revision):
    from tracker import build_identity

    (tmp_path / 'pyproject.toml').write_text('[project]\nversion = "2.3.4"\n')
    if revision is not None:
        (tmp_path / 'source-revision').write_text(revision + '\n')
    read = build_identity.read
    monkeypatch.setattr(build_identity, 'read', lambda _: read(tmp_path))
    c = ProjectedClient(create_app(tmp_path / 'absent.db'))
    assert c.get('/readyz').status_code == 503
    response = c.get('/api/v2/version')
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert response.json() == {'version': '2.3.4', 'source_revision': revision if revision == 'a' * 40 else None}
    assert c.get('/openapi.json').json()['info']['version'] == response.json()['version']


def test_snapshot_reload_same_generation(tmp_path,snapshot):
    c,db=client(tmp_path,snapshot)
    assert c.get('/api/v2/packages').json()['total']==5
    snapshot['sources'].pop('untracked');state.commit(db,snapshot, previous=state.read_cached(db))
    assert c.get('/api/v2/packages').json()['total']==4


def test_only_current_routes_and_monitor_export_are_published(tmp_path, snapshot):
    c, _ = client(tmp_path, snapshot)
    schema = c.get('/openapi.json').json()
    assert not any(path.startswith('/api/v1/') for path in schema['paths'])
    for path in ('packages', 'packages/binutils', 'tracks/binutils', 'targets', 'status', 'export', 'presentation'):
        assert c.get('/api/v1/' + path).status_code == 404
    exported = c.get('/api/v2/export').json()
    assert exported['schema'] == 2
    package = next(row for row in exported['packages'] if row['name'] == 'binutils')
    detail = c.get('/api/v2/packages/binutils').json()
    assert package['monitors'] == detail['monitors']
    assert set(package) == {'name', 'detail_url', 'monitors'}


def test_status_projects_health_without_exposing_collector_checkpoint(tmp_path, snapshot):
    component = {'attempted_at': '2026-01-01T00:00:00Z', 'error': 'provider unavailable',
                 'next_poll_at': '2026-01-01T00:10:00Z', 'page': 2,
                 'batch': [{'body': 'x' * 100000}], 'pr_progress': {'detail': {'body': 'private checkpoint'}},
                 'future_internal_field': {'raw': 'not a health field'}}
    snapshot['components']['github:example/repo'] = component
    c, db = client(tmp_path, snapshot)
    before = state.read(db)
    response = c.get('/api/v2/status')
    assert response.status_code == 200
    assert response.json()['components']['github:example/repo'] == {
        key: component[key] for key in ('attempted_at', 'error', 'next_poll_at', 'page')}
    assert len(response.content) < 100000
    assert state.read(db) == before


def test_export_stream_matches_model_and_keeps_borrowed_snapshot(tmp_path, snapshot, monkeypatch):
    import asyncio
    import json
    from tracker.api import MonitorExport
    c, _ = client(tmp_path, snapshot)
    c.app.state.projection.refresh()
    snap, index, collection = c.app.state.projection.read()
    expected = MonitorExport(collection=collection, targets=snap['targets'], packages=index.rows)
    endpoint = next(route.endpoint for route in c.app.routes if getattr(route, 'path', None) == '/api/v2/export')
    response = endpoint()
    # A later publication must not mix rows into the already opened download.
    monkeypatch.setattr(c.app.state.projection, 'read', lambda: pytest.fail('borrowed twice'))
    async def consume():
        return b''.join([chunk async for chunk in response.body_iterator])
    assert json.loads(asyncio.run(consume())) == expected.model_dump(mode='json', by_alias=True)
