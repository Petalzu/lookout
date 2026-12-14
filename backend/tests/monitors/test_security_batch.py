"""Batched advisory transport does not invent successful empty observations."""
import json

import httpx
import pytest

from tracker.monitors.schedule import Schedule
from tracker.monitors.security import monitor
from tracker.providers.client import IO


def test_osv_batch_deduplicates_identities_and_details_across_pages():
    calls = []

    def send(request):
        path = request.url.path
        calls.append(path)
        if path.endswith('/querybatch'):
            queries = json.loads(request.content)['queries']
            if len(queries) == 1:
                assert queries[0]['page_token'] == 'next'
                return httpx.Response(200, json={'results': [{}]})
            assert [q['version'] for q in queries] == ['1', '2', '3', '4']
            advisory = {'id': 'OSV-1', 'modified': '2025-01-01T00:00:00Z'}
            return httpx.Response(200, json={'results': [
                {'vulns': [advisory], 'next_page_token': 'next'}, {'vulns': [advisory]}, {}, {},
            ]})
        assert path.endswith('/OSV-1')
        return httpx.Response(200, json={'id': 'OSV-1', 'modified': '2025-01-01T00:00:00Z', 'affected': []})

    jobs = [(name, {'inputs': {'ecosystem': 'PyPI', 'name': 'widget'}, 'subject': {'version': version}},
             {}, Schedule(3600)) for name, version in [('a', '1'), ('duplicate', '1'), ('b', '2'),
                                                       ('c', '3'), ('d', '4')]]
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        prepared = monitor.prepare(jobs, IO(client=client))
    assert prepared['a'][0] == prepared['duplicate'][0] == prepared['b'][0]
    assert prepared['a'][0][0]['id'] == 'OSV-1'
    assert prepared['c'][0] == prepared['d'][0] == []
    # Four unique single queries + one continuation vs two batches + one detail.
    assert calls == ['/v1/querybatch', '/v1/vulns/OSV-1', '/v1/querybatch']


def test_invalid_batch_never_becomes_an_empty_success():
    jobs = [(name, {'inputs': {'ecosystem': 'PyPI', 'name': name}, 'subject': {'version': '1'}},
             {}, Schedule(3600)) for name in ('a', 'b')]
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={'results': []}))) as client:
        prepared = monitor.prepare(jobs, IO(client=client))
    assert all(isinstance(result[0], ValueError) for result in prepared.values())


def test_epss_union_only_once_and_distributes_scores(monkeypatch):
    entries = {
        'a': [{'id': 'CVE-2025-1000', 'aliases': ['CVE-2025-1001']}],
        'b': [{'id': 'CVE-2025-1001', 'aliases': ['CVE-2025-1002']}],
    }
    calls = []

    def send(request):
        assert request.url.host == 'api.first.org'
        cves = request.url.params['cve'].split(',')
        calls.append(cves)
        return httpx.Response(200, json={'data': [
            {'cve': cve, 'epss': '0.1', 'date': '2025-01-02'} for cve in cves]})

    monkeypatch.setattr(monitor, 'query', lambda *args: None)
    monkeypatch.setattr(monitor, 'load_entries', lambda subject, settings, io: entries[settings['name']])
    jobs = [(name, {'inputs': {'name': name}, 'subject': {'version': '1'}}, {}, Schedule(3600))
            for name in entries]
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        prepared = monitor.prepare(jobs, IO(client=client))
    assert calls == [['CVE-2025-1000', 'CVE-2025-1001', 'CVE-2025-1002']]
    assert prepared['a'][2][0] == dict.fromkeys(('CVE-2025-1000', 'CVE-2025-1001'), (0.1, '2025-01-02'))
    assert prepared['b'][2][0] == dict.fromkeys(('CVE-2025-1001', 'CVE-2025-1002'), (0.1, '2025-01-02'))


def test_epss_batches_respect_encoded_list_limit():
    ids = [f'CVE-2025-{number:048d}' for number in range(100)]
    batches = list(monitor.epss_batches(ids))
    assert [cve for batch in batches for cve in batch] == ids
    assert len(batches) > 1
    assert all(len(','.join(batch)) <= 2000 and len(batch) <= 100 for batch in batches)


def test_batch_keeps_completed_rows_when_a_sibling_cannot_finish():
    from types import SimpleNamespace
    for tail in ({'error': 'failed'}, {'results': [{'next_page_token': 'p'}]}, {'results': []}):
        pages = iter([{'results': [{}, {'next_page_token': 'p'}, {'error': 'invalid row'}]}, tail])
        result = monitor.osv_batch([{}, {}, {}], SimpleNamespace(json=lambda *_: next(pages)), None)
        assert result[0] == []
        assert all(isinstance(error, Exception) for error in result[1:])


def test_batch_and_single_agree_after_compacting_pending_queries():
    from types import SimpleNamespace

    advisory = {'id': 'OSV-fixture', 'modified': '2025-01-01T00:00:00Z', 'affected': []}
    settings = {'ecosystem': 'PyPI', 'name': 'widget'}
    subjects = [{'version': str(n)} for n in (1, 2, 3)]

    def page(query, *, batched):
        if query['version'] == '1':
            return {}
        if query['version'] == '2':
            return {'error': 'invalid row'}
        if 'page_token' not in query:
            return {'next_page_token': 'more'}
        assert query['page_token'] == 'more'
        return {'vulns': [{k: advisory[k] for k in ('id', 'modified')} if batched else advisory]}

    def read(method, url, body):
        if url.endswith('/querybatch'):
            return {'results': [page(q, batched=True) for q in body['queries']]}
        return page(body, batched=False)

    io = SimpleNamespace(json=read)
    def detail(identity, modified):
        assert (identity, modified) == (advisory['id'], advisory['modified'])
        return advisory

    batched = monitor.osv_batch([monitor.query(s, settings) for s in subjects], io, detail)
    for index, expected in ((0, []), (2, [advisory])):
        assert monitor.osv(subjects[index], settings, io) == batched[index] == expected
    with pytest.raises(ValueError):
        monitor.osv(subjects[1], settings, io)
    assert isinstance(batched[1], ValueError)


def test_revision_race_requeries_only_the_affected_identity():
    calls = []
    latest = {'id': 'OSV-1', 'modified': '2026-02-01T00:00:00Z', 'affected': []}

    def send(request):
        calls.append(request.url.path)
        if request.url.path.endswith('/querybatch'):
            return httpx.Response(200, json={'results': [
                {'vulns': [{'id': latest['id'], 'modified': '2026-01-01T00:00:00Z'}]}, {},
            ]})
        if request.url.path.endswith('/query'):
            assert json.loads(request.content)['package']['name'] == 'a'
            return httpx.Response(200, json={'vulns': [latest]})
        return httpx.Response(200, json=latest)

    jobs = [(name, {'inputs': {'ecosystem': 'PyPI', 'name': name}, 'subject': {'version': '1'}},
             {}, Schedule(3600)) for name in ('a', 'b')]
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        prepared = monitor.prepare(jobs, IO(client=client))
    assert prepared['a'][0] == [latest]
    assert prepared['b'][0] == []
    assert calls == ['/v1/querybatch', '/v1/vulns/OSV-1', '/v1/query']


def test_osv_reason_survives_generic_monitor_error_projection():
    from tracker.monitors.model import CheckError
    from tracker.monitors.runner import failed

    fact = failed({'scope': 'current', 'fingerprint': 'fixture'}, {},
                  CheckError('osv_detail_identity_mismatch'), '2026-01-01T00:00:00Z')
    assert fact['error'] == 'osv_detail_identity_mismatch'
    assert fact['status'] == 'error'


@pytest.mark.parametrize(('left', 'right', 'same'), [
    ('2026-02-01T00:00:00Z', '2026-02-01T01:00:00.000+01:00', True),
    ('2026-02-01T00:00:00.123456789Z', '2026-02-01T00:00:00.1234567890+00:00', True),
    ('2026-02-01T00:00:00.123456789Z', '2026-02-01T00:00:00.123456788Z', False),
    ('2026-02-01T00:00:00.1Z', '2026-02-01T00:00:01Z', False),
    ('2026-02-01T00:00:00', '2026-02-01T00:00:00Z', False),
])
def test_advisory_revision_precision(left, right, same):
    assert monitor.same_advisory_revision(left, right) is same


@pytest.mark.parametrize(('detail_id', 'expected'), [('OSV-1', ['OSV-1']), ('different', None)])
def test_wire_timestamp_representation_does_not_trigger_requery(detail_id, expected):
    latest = {'id': detail_id, 'modified': '2026-02-01T00:00:00.000Z', 'affected': []}

    def send(request):
        if request.url.path.endswith('/querybatch'):
            return httpx.Response(200, json={'results': [
                {'vulns': [{'id': 'OSV-1', 'modified': '2026-02-01T00:00:00Z'}]}, {},
            ]})
        assert request.url.path.endswith('/vulns/OSV-1')
        return httpx.Response(200, json=latest)

    jobs = [(name, {'inputs': {'ecosystem': 'PyPI', 'name': name}, 'subject': {'version': '1'}},
             {}, Schedule(3600)) for name in ('a', 'b')]
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        prepared = monitor.prepare(jobs, IO(client=client))
    value = prepared['a'][0]
    if expected is None:
        assert value.code == 'osv_detail_identity_mismatch'
    else:
        assert [row['id'] for row in value] == expected
    assert prepared['b'][0] == []


def test_appstream_microsecond_summary_does_not_exhaust_single_query_budget():
    # Minimal projection of the AppStream CVE-2026-136413 wire observation.
    summary = {'id': 'CVE-2026-136413', 'modified': '2026-11-27T11:12:26.546246Z'}
    detail = {**summary, 'modified': '2026-11-27T11:12:26.546246251Z', 'affected': []}
    assert not monitor.same_advisory_revision(detail['modified'], summary['modified'])
    assert not monitor.matches_batch_revision(summary['modified'], detail['modified'])
    assert not monitor.matches_batch_revision(detail['modified'], '2026-11-27T11:12:26.546245Z')
    assert not monitor.matches_batch_revision(detail['modified'], '2026-11-27T11:12:26.546247Z')

    count = monitor.OSV_REVISION_REQUERIES + 4
    calls = []

    def send(request):
        calls.append(request.url.path)
        if request.url.path == '/v1/querybatch':
            return httpx.Response(200, json={'results': [{'vulns': [summary]}] * count + [{}]})
        if request.url.path == '/data/v1/epss':
            return httpx.Response(200, json={'data': []})
        assert request.url.path == '/v1/vulns/' + summary['id']
        return httpx.Response(200, json=detail)

    names = [f'fixture{i}' for i in range(count)] + ['empty']
    jobs = [(name, {'inputs': {'ecosystem': 'PyPI', 'name': name}, 'subject': {'version': '1.2.1'}},
             {}, Schedule(3600)) for name in names]
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        prepared = monitor.prepare(jobs, IO(client=client))
    assert all(prepared[name][0] == [detail] for name in names[:-1])
    assert prepared['empty'][0] == []
    assert calls == ['/v1/querybatch', '/v1/vulns/' + summary['id'], '/data/v1/epss']

def test_nvd_jobs_do_not_block_osv_batch_preparation():
    requested = []

    def send(request):
        requested.append(request.url.path)
        assert request.url.path == '/v1/querybatch'
        return httpx.Response(200, json={'results': [{}, {}]})

    jobs = [(name, {'inputs': inputs, 'subject': {'version': '1'}}, {}, Schedule(3600))
            for name, inputs in [('nvd', {'vendor': 'nvd', 'product': 'widget'}),
                                 ('a', {'ecosystem': 'PyPI', 'name': 'a'}),
                                 ('b', {'ecosystem': 'PyPI', 'name': 'b'})]]
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        prepared = monitor.prepare(jobs, IO(client=client))
    assert set(prepared) == {'a', 'b'}
    assert requested == ['/v1/querybatch']
