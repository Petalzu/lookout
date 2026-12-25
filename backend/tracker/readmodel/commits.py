"""Commit projections consume one saved snapshot, never Git or provider IO."""
import base64
import json
from datetime import UTC, datetime
from urllib.parse import quote

from tracker import state
from tracker.monitors.commits.model import batch_identity, digest
from tracker.monitors.version.compare import evaluate

PAGE_SIZE = 20


class InvalidCursor(ValueError):
    pass


def _observation(snapshot, name, version, now):
    saved = snapshot.get('commits_batches', {}).get(name, {})
    batch, policy = saved.get('active'), saved.get('policy')
    repository = (batch or policy or {}).get('repository')
    components = snapshot.get('components', {})
    checks = [components.get('commits:' + (repository or ''), {}),
              components.get('commits:package:' + name, {})]
    error = next((check['error'] for check in checks if check.get('error')), None)
    attempted = max((check['attempted_at'] for check in checks if check.get('attempted_at')), default=None)
    if not batch:
        return batch, repository, dict(configured=bool(policy), stale=bool(error), checked_at=None,
                    status='error' if error else 'pending' if policy else 'not_configured',
                    attempted_at=attempted, error=error, failures=[])
    changed = (version.source_unavailable or version.identity_conflict
               or any(batch.get(key) != value for key, value in batch_identity(version).items()))
    expired = batch.get('checked_at') and state.stale(batch, now, batch.get('stale_after_seconds', 86400))
    gaps = {None, 'no_candidate_release', 'target_unresolved', 'pending', 'unsupported_commit_shape',
            'association_only', 'shallow_history'}
    failures = sorted({f'{side}: {reason}'
                       for item in batch['entries'] for side, value in item['sides'].items()
                       if (reason := value.get('error') or value.get('reason')) not in gaps})
    attempts = [value for value in (attempted, batch.get('attempted_at')) if value]
    return batch, repository, dict(configured=True, failures=failures,
                status='input_changed' if changed else 'error' if error else 'expired' if expired else batch['status'],
                stale=bool(changed or expired or error), checked_at=batch.get('checked_at'),
                attempted_at=max(attempts, default=None), error=error,
                note='Counts cover the published candidate subset; historical evidence does not establish current behavior.')


def _entries(snapshot, batch, selected, stale):
    records = snapshot.get('commits_records', {}).get(batch['repository'], {})
    result = []
    for entry in selected:
        record = records.get(entry['oid'], {})
        result.append({**entry, 'subject': record.get('subject', entry['oid'])[:8192],
                       'committed_at': record.get('committed_at'),
                       'url': batch['web_url'] + '/commit/' + entry['oid'],
                       'stale': bool(stale or any(side.get('retained') for side in entry['sides'].values()))})
    return result


def project(context):
    batch, repository, check = _observation(context.snapshot, context.name, context.version, context.now)
    if not batch:
        dimensions = {'commits:repository': [repository]} if repository else {}
        return dict(check=check, dimensions=dimensions, data=dict(kind='commits', entries=[], selected=0, total=0,
                    batch_id=None, repository=repository, coverage={}, labels=[], history_url=None))
    entries = _entries(context.snapshot, batch, batch['entries'], check['stale'])
    statuses = sorted({side['status'] for item in entries for side in item['sides'].values()
                       if side.get('reason') != 'no_candidate_release'})
    rules = sorted({reason['rule'] for item in entries for reason in item['reasons']})
    return dict(check=check, dimensions={'commits:status': statuses, 'commits:repository': [batch['repository']],
                'commits:rule': rules, 'findings:commits': ['yes'] if entries else []}, data=dict(kind='commits', entries=entries, selected=batch['selected'],
                total=batch['total'], batch_id=batch['id'], repository=batch['repository'],
                coverage=batch['coverage'], labels=[],
                history_url='/packages/' + quote(context.name, safe='') + '/commits'))


def page_cursor(batch_id, offset, status=None, rule=None):
    signature = digest({'batch': batch_id, 'status': status, 'rule': rule})
    token = json.dumps({'signature': signature, 'offset': offset}, separators=(',', ':'))
    return base64.urlsafe_b64encode(token.encode()).decode().rstrip('=')


def page(snapshot, name, *, cursor=None, per_page=PAGE_SIZE, status=None, rule=None, now=None):
    if not 1 <= per_page <= 50:
        raise ValueError('per_page must be in 1..50')
    now = now or datetime.now(UTC)
    batch, repository, check = _observation(snapshot, name, evaluate(snapshot, name, now), now)
    offset = 0
    if cursor:
        try:
            if len(cursor) > 1024:
                raise ValueError()
            token = json.loads(base64.urlsafe_b64decode(cursor + '=' * (-len(cursor) % 4)))
            offset = token.get('offset') if isinstance(token, dict) else None
            if (not batch or type(offset) is not int or not 0 < offset < len(batch['entries'])
                    or cursor != page_cursor(batch['id'], offset, status, rule)):
                raise ValueError
        except ValueError:
            raise InvalidCursor('Commit batch or filters changed; refresh the first page.') from None
    if not batch:
        return dict(items=[], total=0, next_cursor=None, batch_id=None, coverage={}, check=check,
                    repository=repository)
    # The collector publishes candidates in OID order.
    items = [entry for entry in batch['entries']
             if (status is None or any(side['status'] == status and side.get('reason') != 'no_candidate_release'
                                         for side in entry['sides'].values()))
             and (rule is None or any(reason['rule'] == rule for reason in entry['reasons']))]
    result = _entries(snapshot, batch, items[offset:offset + per_page], check['stale'])
    next_cursor = None
    if offset + per_page < len(items):
        next_cursor = page_cursor(batch['id'], offset + per_page, status, rule)
    return dict(items=result, total=len(items), next_cursor=next_cursor, batch_id=batch['id'],
                coverage=batch['coverage'], check=check, repository=repository)
