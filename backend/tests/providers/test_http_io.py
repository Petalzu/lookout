"""Transport boundaries use pooled clients and bounded decoded responses."""
from contextlib import closing
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import threading
from urllib.parse import parse_qs

import httpx
import pytest

from tests.helpers.discovery import response, snapshot
from tracker.monitors.build import obs
from tracker.monitors.version import discover
from tracker.providers import client as monitor_io, http as http_io


def test_obs_and_monitor_requests_share_product_identity(config):
    observed = []
    def handle(request):
        observed.append(request.headers['User-Agent'])
        return httpx.Response(200, json={})
    client = obs.Client(config, attempts=1)
    try:
        headers = client.client.headers
        with httpx.Client(transport=httpx.MockTransport(handle), headers=headers) as transport:
            client.client.close()
            client.client = transport
            client.get('/metadata')
            monitor_io.IO(client=transport).json('GET', 'https://example.org/metadata')
        assert observed == [http_io.USER_AGENT, http_io.USER_AGENT]
    finally:
        client.close()


def test_cached_inputs_keep_their_observation_time(tmp_path, monkeypatch):
    clock = [1000000000.0]
    requests = []
    monkeypatch.setattr(monitor_io.time, 'time', lambda: clock[0])
    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={'value': 'fixture'})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        first = monitor_io.IO(tmp_path, client=client).for_hosts({'example.org'})
        assert first.json('GET', 'https://example.org/fact') == {'value': 'fixture'}
        stamp = first.observed_at
        clock[0] += 100
        second = monitor_io.IO(tmp_path, client=client).for_hosts({'example.org'})
        assert second.json('GET', 'https://example.org/fact') == {'value': 'fixture'}
        assert second.observed_at == stamp and len(requests) == 1
        clock[0] += 30000
        third = monitor_io.IO(tmp_path, client=client).for_hosts({'example.org'})
        third.json('GET', 'https://example.org/fact')
        assert third.observed_at > stamp and len(requests) == 2


@pytest.mark.parametrize('status', [429, 503])
def test_retry_after_arriving_during_pacing_blocks_waiting_request(monkeypatch, status):
    clock = [100.0]
    first_started, pacing_started, release = (threading.Event() for _ in range(3))
    requests = []

    def handle(request):
        requests.append(str(request.url))
        if request.url.path == '/limited':
            first_started.set()
            assert pacing_started.wait(5)
            return httpx.Response(status, headers={'Retry-After': '3600'})
        return httpx.Response(200, json={'ok': True})

    def paced_sleep(delay):
        pacing_started.set()
        assert release.wait(5)
        clock[0] += delay

    monkeypatch.setattr(monitor_io.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(monitor_io.time, 'sleep', paced_sleep)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        owner = monitor_io.IO(client=client)
        io = owner.for_hosts({'example.org', 'other.invalid'})
        assert io.json('GET', 'https://example.org/cached') == {'ok': True}
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(io.json, 'GET', 'https://example.org/limited', min_interval=1)
            try:
                assert first_started.wait(5)
                second = pool.submit(io.json, 'GET', 'https://example.org/waiting', min_interval=1)
                with pytest.raises(httpx.HTTPStatusError):
                    first.result(timeout=5)
            finally:
                release.set()
            with pytest.raises(ValueError, match='cooldown'):
                second.result(timeout=5)
        assert io.json('GET', 'https://example.org/cached') == {'ok': True}
        assert io.json('GET', 'https://other.invalid/fact') == {'ok': True}
        assert requests == [
            'https://example.org/cached', 'https://example.org/limited',
            'https://other.invalid/fact',
        ]
        clock[0] = 3700.0
        assert io.json('GET', 'https://example.org/after-cooldown') == {'ok': True}


class Stream(httpx.SyncByteStream):
    def __init__(self, parts, clock=None):
        self.parts = parts
        self.clock = clock
        self.closed = False

    def __iter__(self):
        for part in self.parts:
            if self.clock is not None:
                self.clock[0] += 1
            yield part

    def close(self):
        self.closed = True


@pytest.mark.parametrize('phase', ['headers', 'chunks', 'end'])
def test_response_budget_rejects_late_completion_and_closes_stream(monkeypatch, phase):
    clock = [0.0]
    monkeypatch.setattr(http_io.time, 'monotonic', lambda: clock[0])
    class Body(Stream):
        def __iter__(self):
            yield from super().__iter__()
            if phase == 'end':
                clock[0] = 10
    body = Body([b'a', b'b', b'c'], clock if phase == 'chunks' else None)
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=body))) as client:
        deadline = 2
        with pytest.raises(httpx.ReadTimeout, match='elapsed-time budget'):
            with client.stream('GET', 'https://example.org/test') as reply:
                if phase == 'headers':
                    clock[0] = 10
                http_io.read_response(reply, max_bytes=1024, deadline=deadline)
    assert body.closed


def test_response_limit_applies_after_decompression():
    raw = gzip.compress(b'a' * 10000)
    assert len(raw) < 100
    with httpx.Client(transport=httpx.MockTransport(lambda request:
            httpx.Response(200, headers={'Content-Encoding': 'gzip'}, stream=Stream([raw])))) as client:
        with pytest.raises(ValueError, match='size limit'):
            with client.stream('GET', 'https://example.org/test') as reply:
                http_io.read_response(reply, max_bytes=100, deadline=float('inf'))


@pytest.mark.parametrize('caller,budget', [('discovery', 20), ('monitor', 30), ('obs', 20), ('github', 30)])
def test_request_budget_starts_before_headers(config, monkeypatch, caller, budget):
    clock = [0.0]
    monkeypatch.setattr(http_io.time, 'monotonic', lambda: clock[0])
    def late_headers(request):
        clock[0] = budget + 1
        return httpx.Response(200, stream=Stream([b'{}']))
    with httpx.Client(transport=httpx.MockTransport(late_headers)) as client:
        if caller == 'discovery':
            record = discover.fetch_project('widget', client)
            assert record['error'] == 'ReadTimeout'
            assert record['http_status'] == 200
            assert 'body' not in record and 'body_sha256' not in record
        elif caller == 'github':
            from tracker.providers.github import Client
            owner = Client(1, io=monitor_io.IO(client=client))
            with pytest.raises(httpx.ReadTimeout):
                owner.get('/repos/example/project/issues')
        elif caller == 'monitor':
            owner = monitor_io.IO(client=client)
            with pytest.raises(httpx.ReadTimeout):
                owner.for_hosts({'example.org'}).json('GET', 'https://example.org/fact')
            with pytest.raises(ValueError, match='failed earlier'):
                owner.for_hosts({'example.org'}).json('GET', 'https://example.org/fact')
        else:
            owner = obs.Client(config, attempts=1)
            owner.client.close()
            owner.client = client
            with pytest.raises(httpx.ReadTimeout):
                owner.get('/build/project/_result')


def test_discovery_keeps_status_hash_and_sanitized_failure():
    body = json.dumps(response()).encode()
    def handle(request):
        if request.url.params['name'] == 'failed':
            raise httpx.ConnectError('secret-token-at-provider', request=request)
        return httpx.Response(200, content=body)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        record = discover.fetch_project('widget', client)
        assert record['body'] == response()
        assert record['body_sha256'] == hashlib.sha256(body).hexdigest()
        assert record['http_status'] == 200 and record['at']
        failed = discover.fetch_project('failed', client)
        assert failed['error'] == 'ConnectError' and 'secret-token' not in str(failed)
        assert not client.is_closed


def test_discovery_run_shares_one_client_and_closes_it(tmp_path, monkeypatch):
    native = tmp_path / 'native.toml'
    native.write_text('')
    config = {'native': {}, 'packages': {}, 'nvpath': str(native),
              'input_hashes': {str(native): hashlib.sha256(b'').hexdigest()},
              'nv_digest': hashlib.sha256(b'').hexdigest()}
    data = snapshot()
    data['generation'] = 1
    data['sources']['gadget'] = deepcopy(data['sources']['widget'])
    data['specs']['gadget'] = deepcopy(data['specs']['widget'])
    data['specs']['gadget']['metadata'].update(name='gadget', url='https://github.com/team/gadget')
    monkeypatch.setattr(discover.cfg, 'load', lambda path: config)
    monkeypatch.setattr(discover.state, 'read', lambda path: data)
    requested = []
    def handle(request):
        name = parse_qs(request.url.query.decode())['name'][0]
        requested.append(name)
        record = response()
        record['items'][0].update(name=name, homepage='https://github.com/team/' + name)
        return httpx.Response(200, json=record)
    constructor = httpx.Client
    clients = []
    def pooled(**options):
        assert options['limits'].max_connections == options['limits'].max_keepalive_connections == 4
        assert options['timeout'].as_dict() == dict(connect=20, read=20, write=20, pool=20)
        client = constructor(transport=httpx.MockTransport(handle), **options)
        clients.append(client)
        return client
    monkeypatch.setattr(discover.httpx, 'Client', pooled)
    output = tmp_path / 'evidence'
    discover.main(['--config', 'unused', '--db', 'unused', '--output', str(output)])
    assert sorted(requested) == ['gadget', 'widget']
    assert len(clients) == 1 and clients[0].is_closed
    assert native.read_bytes() == b''


def test_monitor_reuses_owned_connections_and_keeps_injected_client(monkeypatch):
    constructor = httpx.Client
    seen = []
    clients = []
    def pooled(**options):
        seen.append(options)
        client = constructor(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})), **options)
        clients.append(client)
        return client
    monkeypatch.setattr(monitor_io.httpx, 'Client', pooled)
    owner = monitor_io.IO(workers=7)
    owner.json('GET', 'https://example.org/first')
    owner.json('GET', 'https://example.org/second')
    assert len(clients) == 1
    assert seen[0]['limits'].max_connections == seen[0]['limits'].max_keepalive_connections == 1
    assert seen[0]['timeout'].as_dict() == dict(connect=15, read=15, write=15, pool=15)
    owner.close()
    assert clients[0].is_closed
    with constructor() as injected:
        monitor_io.IO(client=injected, workers=1).close()
        assert not injected.is_closed


def test_failed_proxy_tls_does_not_exhaust_next_request(monkeypatch):
    class Proxy(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def do_CONNECT(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
            self.close_connection = True

        def do_GET(self):
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Proxy)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    monkeypatch.setenv('TRACKER_MONITOR_PROXY', f'http://127.0.0.1:{server.server_port}')
    constructor = httpx.Client
    def finite(**options):
        options['timeout'] = 0.2
        return constructor(**options)
    monkeypatch.setattr(monitor_io.httpx, 'Client', finite)
    owner = monitor_io.IO(workers=1)
    try:
        with pytest.raises(httpx.ConnectError):
            owner.json('GET', 'https://broken.invalid/handshake')
        assert owner.json('GET', 'http://healthy.invalid/fact') == {'ok': True}
    finally:
        owner.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_transport_failure_does_not_close_another_workers_request(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    constructor = httpx.Client
    clients = []
    def handle(request):
        if request.url.host == 'broken.invalid':
            raise httpx.ConnectError('fixture failure', request=request)
        entered.set()
        assert release.wait(5)
        return httpx.Response(200, json={'ok': True})
    def pooled(**options):
        client = constructor(transport=httpx.MockTransport(handle), **options)
        clients.append(client)
        return client
    monkeypatch.delenv('TRACKER_MONITOR_PROXY', raising=False)
    monkeypatch.setattr(monitor_io.httpx, 'Client', pooled)
    owner = monitor_io.IO(workers=2)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            successful = pool.submit(owner.json, 'GET', 'https://healthy.invalid/fact')
            try:
                assert entered.wait(5)
                failed = pool.submit(owner.json, 'GET', 'https://broken.invalid/handshake')
                with pytest.raises(httpx.ConnectError):
                    failed.result(timeout=5)
                assert len(clients) == 2
                assert not clients[0].is_closed and clients[1].is_closed
            finally:
                release.set()
            assert successful.result(timeout=5) == {'ok': True}
    finally:
        owner.close()
    assert all(client.is_closed for client in clients)


def test_obs_pool_matches_source_workers(config, monkeypatch):
    seen = []
    constructor = httpx.Client
    def pooled(**options):
        seen.append(options)
        return constructor(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b'<directory/>')), **options)
    monkeypatch.setattr(obs.httpx, 'Client', pooled)
    config['collector'].update(timeout_seconds=3, source_workers=7)
    owner = obs.Client(config, attempts=1)
    try:
        assert seen[0]['limits'].max_connections == seen[0]['limits'].max_keepalive_connections == 7
        assert seen[0]['timeout'].as_dict() == dict(connect=3, read=3, write=3, pool=3)
        assert owner.get('/source/project') == b'<directory/>'
    finally:
        owner.close()


def test_obs_finite_header_timeout(config):
    release = threading.Event()
    entered = threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            entered.set()
            release.wait(2)
        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    config['obs']['api_url'] = f'http://127.0.0.1:{server.server_port}'
    config['collector'].update(timeout_seconds=0.1, source_workers=3)
    owner = obs.Client(config, attempts=1)
    try:
        assert owner.client.timeout.as_dict() == dict(connect=0.1, read=0.1, write=0.1, pool=0.1)
        with pytest.raises(httpx.ReadTimeout):
            owner.get('/delayed-headers')
        assert entered.is_set()
    finally:
        release.set()
        owner.close()
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize('stored', [
    '[1]',
    '{"time":"invalid","data":{}}',
    '{"time":1000}',
    '{"time":1000,"error":true}',
    '{"time":true,"data":{}}',
    '{"time":-1,"data":{}}',
    '{"time":1001,"data":{}}',
    '{"time":NaN,"data":{}}',
    '{"time":Infinity,"data":{}}',
    '{"time":' + '9' * 400 + ',"data":{}}',
    '{broken',
])
def test_invalid_monitor_disk_cache_is_replaced_not_a_persistent_failure(tmp_path, monkeypatch, stored):
    monkeypatch.setattr(monitor_io.time, 'time', lambda: 1000)
    url = 'https://example.org/release'
    key = hashlib.sha256(json.dumps(['GET', url, None], sort_keys=True).encode()).hexdigest()
    path = tmp_path / (key + '.json')
    path.write_text(stored)
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={'fresh': True})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        for _ in range(2):
            assert monitor_io.IO(tmp_path, client=client).json('GET', url) == {'fresh': True}
    assert len(calls) == 1
    assert json.loads(path.read_text()) == {'time': 1000, 'data': {'fresh': True}}


def test_monitor_failure_memo_is_shared_in_run_but_never_persisted(tmp_path):
    calls = []

    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError('fixture unavailable')
        return httpx.Response(200, content=b'null')

    url = 'https://example.org/release'
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        owner = monitor_io.IO(tmp_path, client=client)
        with pytest.raises(httpx.ConnectError):
            owner.json('GET', url)
        with pytest.raises(ValueError, match='failed earlier'):
            owner.json('GET', url)
        assert list(tmp_path.iterdir()) == []
        assert monitor_io.IO(tmp_path, client=client).json('GET', url) is None
        assert monitor_io.IO(tmp_path, client=client).json('GET', url) is None
    assert len(calls) == 2


@pytest.mark.parametrize('operation', ['stat', 'mkdir', 'write_text', 'replace'])
def test_monitor_cache_io_failure_does_not_discard_provider_success(tmp_path, monkeypatch, operation):
    url = 'https://example.org/release'
    key = hashlib.sha256(json.dumps(['GET', url, None], sort_keys=True).encode()).hexdigest()
    path = tmp_path / (key + '.json')
    path.write_text('{broken')
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={'fresh': True})

    original = getattr(Path, operation)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        owner = monitor_io.IO(tmp_path, client=client)
        scoped = owner.for_hosts({'example.org'})
        with monkeypatch.context() as fault:
            def unavailable(self, *args, **kwargs):
                if self == tmp_path or self.parent == tmp_path:
                    raise PermissionError('fixture cache unavailable')
                return original(self, *args, **kwargs)
            fault.setattr(Path, operation, unavailable)
            assert scoped.json('GET', url) == {'fresh': True}
            stamp = scoped.observed_at
            assert stamp is not None
            assert scoped.json('GET', url) == {'fresh': True}
        assert len(calls) == 1 and scoped.observed_at == stamp
        # Cache availability recovers without reviving a failure memo.
        assert owner.json('GET', url, max_age=0) == {'fresh': True}
        assert monitor_io.IO(tmp_path, client=client).json('GET', url) == {'fresh': True}
    assert len(calls) == 2


def test_monitor_non_directory_cache_does_not_discard_provider_success(tmp_path):
    cache = tmp_path / 'cache'
    cache.write_text('not a directory')
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={'fresh': True})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        owner = monitor_io.IO(cache, client=client)
        assert owner.json('GET', 'https://example.org/release') == {'fresh': True}
        assert owner.json('GET', 'https://example.org/release') == {'fresh': True}
    assert len(calls) == 1 and cache.read_text() == 'not a directory'


@pytest.mark.parametrize('parts,limit,allowed', [([], 0, True), ([b''], 0, True),
    ([b'x'] * 10000, 10000, True), ([b'x'] * 10001, 10000, False),
    ([b'abc', b'', b'def'], 6, True)])
def test_response_buffer_preserves_fragmented_bodies_and_exact_limit(parts, limit, allowed):
    stream = Stream(parts)
    with closing(httpx.Response(200, stream=stream, request=httpx.Request('GET', 'https://example.org'))) as response:
        if allowed:
            assert http_io.read_response(response, max_bytes=limit, deadline=float('inf')) == b''.join(parts)
        else:
            with pytest.raises(ValueError, match='size limit'):
                http_io.read_response(response, max_bytes=limit, deadline=float('inf'))
    assert stream.closed


@pytest.mark.parametrize('status,headers,expected', [
    (429, {}, 1), (429, {'Retry-After': '3600'}, 1),
    (503, {'Retry-After': '3600'}, 1), (503, {}, 3),
    (500, {}, 3), (408, {}, 3), (404, {}, 1),
])
def test_obs_retry_classification_respects_explicit_backpressure(config, monkeypatch, status, headers, expected):
    calls, sleeps = [], []

    def handle(request):
        calls.append(request)
        return httpx.Response(status, headers=headers)

    owner = obs.Client(config)
    owner.client.close()
    owner.client = httpx.Client(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(obs.time, 'sleep', sleeps.append)
    try:
        with pytest.raises(httpx.HTTPStatusError) as error:
            owner.get('/source/project')
        assert error.value.response.status_code == status
        assert len(calls) == expected
        assert len(sleeps) == expected - 1
    finally:
        owner.close()


def test_conditional_get_keeps_body_age_and_failed_validation_keeps_disk(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(monitor_io.time, 'time', lambda: clock[0])
    replies = iter([
        httpx.Response(200, json={'old': True}, headers={'ETag': '"one"'}),
        httpx.Response(304),
        httpx.Response(502),
        httpx.Response(200, json={'new': True}, headers={'Last-Modified': 'Wed, 01 Jan 2025 00:00:00 GMT'}),
    ])
    validators = []

    def handle(request):
        validators.append(request.headers.get('if-none-match'))
        return next(replies)

    url = 'https://example.org/fact'
    with httpx.Client(transport=httpx.MockTransport(handle)) as transport:
        def read():
            scoped = monitor_io.IO(tmp_path, client=transport, ttl=10).for_hosts({'example.org'})
            return scoped.json('GET', url), scoped.observed_at, scoped.content_at

        original = read()
        clock[0] += 11
        validated = read()
        assert validated[0] == original[0]
        assert validated[1] > original[1] and validated[2] == original[2]
        clock[0] += 9
        assert read() == validated
        clock[0] += 2
        with pytest.raises(httpx.HTTPStatusError):
            read()
        assert read()[0] == {'new': True}
    assert validators == [None, '"one"', '"one"', '"one"']


def test_retry_after_survives_new_collector_without_blocking_healthy_host(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(monitor_io.time, 'time', lambda: clock[0])
    monkeypatch.setattr(monitor_io.time, 'monotonic', lambda: clock[0])
    calls = []
    limited = 'https://example.org/limited'
    healthy = 'https://other.example/healthy'

    def send(request):
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(429, headers={'Retry-After': '120'})
        return httpx.Response(200, json={'ok': True})

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        first = monitor_io.IO(tmp_path, client=client)
        with pytest.raises(httpx.HTTPStatusError) as initial:
            first.json('GET', limited)
        with pytest.raises(monitor_io.CachedProviderFailure) as repeated:
            first.json('GET', limited)
        assert monitor_io.failure_code(initial.value) == monitor_io.failure_code(repeated.value) == 'provider_rate_limited'
        clock[0] += 30
        second = monitor_io.IO(tmp_path, client=client)
        with pytest.raises(monitor_io.ProviderCooldown):
            second.json('GET', limited + '/another')
        assert second.json('GET', healthy) == {'ok': True}
        clock[0] += 90
        assert monitor_io.IO(tmp_path, client=client).json('GET', limited) == {'ok': True}
    assert calls == [limited, healthy, limited]
