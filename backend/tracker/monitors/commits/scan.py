"""Fixed-tip manifests; a cursor advances only with its saved object records."""
from typing import Any

from tracker.monitors.commits.git import GitError
from tracker.monitors.commits.model import json_size


def advance(repo, policy, previous, records, at, budget, *, fetch=True):
    identity = policy.fingerprint
    active: dict[str, Any] = dict(previous) if previous.get('policy') == identity else {}
    if not active or active.get('complete'):
        tip = (repo.fetch(policy.url, policy.ref, depth=policy.fetch_depth, object_format=policy.object_format)
               if fetch else repo.resolve(policy.ref))
        try:
            start = repo.resolve(policy.window_start)
        except GitError as error:
            if error.code == 'git_failed':
                raise GitError('window_start_missing') from error
            raise
        if not repo.is_ancestor(start, tip):
            raise GitError('window_start_unreachable')
        # A deepened shallow history can reveal commits even when the tip is unchanged.
        if (active.get('history_complete') and active.get('tip') and active.get('start') == start
                and (active['tip'] == tip or repo.is_ancestor(active['tip'], tip))):
            ids = active['ids']
            completed = len(ids)
            if active['tip'] != tip:
                ids = ids + repo.commits(tip, exclude=active['tip'], limit=policy.scan_limit)
            if len(ids) > policy.scan_limit:
                raise GitError('commit_limit')
        else:
            ids = repo.commits(tip, exclude=start, limit=policy.scan_limit)
            completed = len(ids) if ids == active.get('ids') else 0
        active = dict(policy=identity, tip=tip, start=start, ids=ids, cursor=completed, complete=False,
                      observed_at=at, history_complete=repo.range_complete(ids), last_complete_tip=active.get('last_complete_tip'))
        repo.run('update-ref', 'refs/lookout/active', tip)
    end = min(active['cursor'] + budget, len(active['ids']))
    missing = [oid for oid in active['ids'][active['cursor']:end] if oid not in records]
    if missing:
        # Only a write needs a new map and a byte budget. A failed round must not mutate its input.
        records = dict(records)
        record_bytes = sum(map(json_size, records.values()))
        for record in repo.read_commits(missing):
            size = json_size(record)
            if size > 1048576:
                raise GitError('commit_record_limit')
            record_bytes += size
            if record_bytes > policy.record_limit_bytes:
                raise GitError('repository_record_limit')
            records[record['oid']] = record
    active.update(cursor=end, attempted_at=at, error=None, complete=end == len(active['ids']))
    if active['complete']:
        active['last_complete_tip'] = active['tip']
    return active, records
