"""Bounded provider HTTP with shared, dated cache. Never used by the API."""
import hashlib
import json
import math
import os
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from queue import Empty, LifoQueue
from urllib.parse import urlsplit

import httpx

from tracker.providers.http import USER_AGENT, read_response


def valid_validator(value):
    return isinstance(value, str) and 0 < len(value) <= 1024 and value.isascii() and value.isprintable()


class ProviderCooldown(ValueError):
    """The upstream host is still within its Retry-After window."""


class CachedProviderFailure(ValueError):
    def __init__(self, reason):
        super().__init__('provider request failed earlier in this run')
        self.reason = reason


def failure_code(error):
    if isinstance(error, CachedProviderFailure):
        return error.reason
    if isinstance(error, ProviderCooldown):
        return 'provider_cooldown'
    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 429:
        return 'provider_rate_limited'
    return type(error).__name__


class IO:
    """Share request results and host pacing within one collection batch.

    Successful responses and host Retry-After deadlines may survive on disk.
    Individual request failures are memoized only for this batch. Injected clients remain caller-owned
    and must disable redirects and configure finite transport timeouts. Close
    this owner only after its worker requests have finished.
    """
    def __init__(self, cache=None, *, client=None, ttl=21600, workers=4):
        self.cache = Path(cache) if cache else None
        if type(workers) is not int or workers < 1:
            raise ValueError('workers must be a positive integer')
        self.client = client
        self.proxy = os.environ.get('TRACKER_MONITOR_PROXY') or None
        self.clients = LifoQueue(workers)
        for _ in range(workers):
            self.clients.put(None)
        self.ttl = ttl
        self.today = datetime.now(UTC).date()
        self.memory, self.locks = {}, defaultdict(threading.Lock)
        self.guard = threading.Lock()
        self.host_locks = defaultdict(threading.Lock)
        self.next_request, self.cooldowns = {}, {}

    def close(self):
        while not self.clients.empty():
            if client := self.clients.get_nowait():
                client.close()

    @contextmanager
    def connection(self):
        if self.client is not None:
            yield self.client
            return
        try:
            client = self.clients.get(timeout=15)
        except Empty:
            raise httpx.PoolTimeout('provider connections are busy') from None
        try:
            if client is None:
                client = httpx.Client(
                    timeout=httpx.Timeout(connect=15, read=15, write=15, pool=15),
                    limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
                    follow_redirects=False, proxy=self.proxy)
            try:
                yield client
            except httpx.TransportError:
                # A failed proxy TLS tunnel can remain active in HTTPX's pool.
                # Exclusive leases let us discard it without closing another request.
                try:
                    client.close()
                finally:
                    client = None
                raise
        finally:
            self.clients.put(client)

    def for_hosts(self, hosts, *, max_age=None):
        return ProviderIO(self, frozenset(hosts), max_age)

    def cooldown_path(self, host):
        if self.cache and host:
            key = hashlib.sha256(host.encode()).hexdigest()
            return self.cache / 'cooldowns' / key
        return None

    def restore_cooldown(self, host):
        if host in self.cooldowns:
            return
        path = self.cooldown_path(host)
        remaining = 0.0
        if path:
            try:
                with path.open('r') as stream:
                    remaining = float(stream.read(128)) - time.time()
            except (OSError, ValueError):
                pass
        self.cooldowns[host] = time.monotonic() + max(0.0, remaining) if math.isfinite(remaining) else 0

    def wait_for_host(self, host, interval):
        if not isinstance(interval, (int, float)) or not math.isfinite(interval) or not 0 <= interval <= 60:
            raise ValueError('invalid provider request interval')
        with self.guard:
            lock = self.host_locks[host]
        with lock:
            self.restore_cooldown(host)
            if self.cooldowns.get(host, 0) > time.monotonic():
                raise ProviderCooldown('provider requested a cooldown')
            delay = self.next_request.get(host, 0) - time.monotonic()
            if delay > 0:
                time.sleep(delay)
                # Another worker may have received Retry-After while we waited.
                if self.cooldowns.get(host, 0) > time.monotonic():
                    raise ProviderCooldown('provider requested a cooldown')
            if interval:
                self.next_request[host] = time.monotonic() + interval

    def defer_host(self, host, retry_after):
        try:
            delay = float(retry_after)
        except (TypeError, ValueError):
            try:
                delay = (parsedate_to_datetime(retry_after) - datetime.now(UTC)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                delay = 60
        if not math.isfinite(delay):
            delay = 60
        with self.guard:
            deadline = time.monotonic() + max(60, delay)
            self.cooldowns[host] = max(self.cooldowns.get(host, 0), deadline)
            path = self.cooldown_path(host)
            if path:
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    temp = path.with_suffix('.tmp')
                    temp.write_text(str(time.time() + self.cooldowns[host] - time.monotonic()))
                    temp.replace(path)
                except OSError:
                    pass  # In-memory throttling remains in force.

    def json(self, method, url, body=None, *, max_age=None, min_interval=0):
        return self._read(method, url, body, max_age=max_age, min_interval=min_interval)

    def text(self, url, *, max_age=None, min_interval=0):
        return self._read('GET', url, None, max_age=max_age, min_interval=min_interval, text=True)

    def _read(self, method, url, body, *, max_age, min_interval, text=False, observed=None, accept=None, cache_version=None):
        identity = [method, url, body] + (['text'] if text else [])
        if accept is not None:
            identity.append(accept)
        if cache_version is not None:
            identity.extend(('version', cache_version))
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        with self.guard:
            lock = self.locks[key]
        with lock:
            now = time.time()
            cached = self.memory.get(key)
            path = self.cache / (key + '.json') if self.cache else None
            if cached is None and path:
                try:
                    if path.is_file() and path.stat().st_size <= 32 * 1024 * 1024:
                        stored = json.loads(path.read_text())
                        # Disk is a disposable success cache, not persistent failure state.
                        if (isinstance(stored, dict) and {'time', 'data'} <= stored.keys()
                                and all(type(stored.get(k, stored['time'])) in (int, float)
                                        and 0 <= stored.get(k, stored['time']) < math.inf
                                        for k in ('time', 'validated'))):
                            cached = stored
                except (OSError, ValueError, OverflowError):
                    # Ignore an unreadable cache entry and fetch from the provider.
                    pass
            ttl = self.ttl if max_age is None else min(self.ttl, max_age)
            if cached and 0 <= now - cached.get('validated', cached['time']) < ttl:
                self.memory[key] = cached
                if cached.get('error'):
                    raise CachedProviderFailure(cached['error'])
                if observed is not None:
                    observed.append((cached['time'], cached.get('validated', cached['time'])))
                return cached['data']
            try:
                host = urlsplit(url).hostname
                self.wait_for_host(host, min_interval)
                deadline = time.monotonic() + 30
                headers = {'User-Agent': USER_AGENT}
                if method == 'GET' and cached and 'data' in cached:
                    headers.update(cached.get('validators', {}) if isinstance(cached.get('validators'), dict) else {})
                    headers = {k: v for k, v in headers.items() if k == 'User-Agent'
                               or k in ('If-None-Match', 'If-Modified-Since') and valid_validator(v)}
                conditional = len(headers) > 1
                if accept is not None:
                    headers['Accept'] = accept
                with self.connection() as client, client.stream(
                        method, url, json=body if method == 'POST' else None,
                        headers=headers) as response:
                    if response.status_code in (429, 503):
                        self.defer_host(host, response.headers.get('Retry-After'))
                    unchanged = conditional and response.status_code == 304
                    if not unchanged:
                        response.raise_for_status()
                    body_bytes = read_response(response, max_bytes=0 if unchanged else (
                        512 * 1024 if text else 16 * 1024 * 1024), deadline=deadline)
                    validators = {request: value for source, request in (
                        ('ETag', 'If-None-Match'), ('Last-Modified', 'If-Modified-Since'))
                        if method == 'GET' and valid_validator(value := response.headers.get(source))}
                if unchanged and cached is not None:
                    data = cached['data']
                    cached = {**cached, 'validated': now, 'validators': {
                        **{k: v for k, v in headers.items() if k in ('If-None-Match', 'If-Modified-Since')}, **validators}}
                else:
                    data = body_bytes.decode('utf-8') if text else json.loads(body_bytes)
                    cached = {'time': now, 'data': data}
                    if validators:
                        cached['validators'] = validators
                if path:
                    try:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        temp = path.with_suffix('.tmp')
                        temp.write_text(json.dumps(cached, separators=(',', ':')))
                        temp.replace(path)
                    except OSError:
                        # Cache persistence is optional; it cannot turn a valid
                        # provider response into a failed observation.
                        pass
                self.memory[key] = cached
                if observed is not None:
                    observed.append((cached['time'], cached.get('validated', cached['time'])))
                return data
            except Exception as error:
                # A broken global KEV endpoint must not be retried for every package.
                self.memory[key] = {'time': now, 'error': failure_code(error)}
                raise


class ProviderIO:
    """Restrict trusted adapters to their declared HTTPS hostnames.

    This checks URL scope, not DNS destinations or arbitrary adapter code;
    adapters are in-process code, not sandboxed plugins.
    """
    def __init__(self, owner, hosts, max_age=None):
        self.owner, self.hosts = owner, hosts
        self.max_age = max_age
        self.today = owner.today
        self.observed = []

    def _oldest(self, clock):
        if self.observed:
            return datetime.fromtimestamp(min(stamps[clock] for stamps in self.observed), UTC).isoformat(timespec='seconds')
        return None

    @property
    def observed_at(self):
        """Oldest successful validation of a representation used by this check."""
        return self._oldest(1)

    @property
    def content_at(self):
        """Oldest download time; a conditional 304 never changes this clock."""
        return self._oldest(0)

    def json(self, method, url, body=None, *, min_interval=0, accept=None, cache_version=None):
        self.validate(method, url)
        return self.owner._read(method, url, body, max_age=self.max_age,
                                min_interval=min_interval, observed=self.observed, accept=accept, cache_version=cache_version)

    def text(self, url, *, min_interval=0):
        self.validate('GET', url)
        return self.owner._read('GET', url, None, max_age=self.max_age,
                                min_interval=min_interval, text=True, observed=self.observed)

    def validate(self, method, url):
        parsed = urlsplit(url)
        if (method not in ('GET', 'POST') or parsed.scheme != 'https'
                or parsed.hostname not in self.hosts or parsed.port not in (None, 443)
                or parsed.username or parsed.password or parsed.fragment):
            raise ValueError('provider URL outside declared HTTPS hosts')
