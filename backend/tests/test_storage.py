"""Real SQLite transactions, migration equivalence and row-sized updates."""
from contextlib import closing
from copy import deepcopy
import json
import sqlite3

import pytest

from tracker import state, storage


def legacy(db, snapshot, stamp=None):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('CREATE TABLE snapshot (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
        conn.execute('INSERT INTO snapshot VALUES (1, ?)', (json.dumps(snapshot),))
        conn.execute('CREATE TABLE snapshot_clock (id INTEGER PRIMARY KEY, revision TEXT, build_checked_at TEXT)')
        conn.execute('INSERT INTO snapshot_clock VALUES (1, ?, ?)', ('old', stamp))


def rows(db):
    with closing(sqlite3.connect(db)) as conn:
        return {tuple(row[:3]): tuple(row[3:]) for row in conn.execute('SELECT * FROM snapshot_records')}


def test_migration_preserves_observations_and_is_idempotent(tmp_path, snapshot):
    db = tmp_path / 'db'
    legacy(db, snapshot, state.utcnow())
    before = state.read(db)
    with pytest.raises(ValueError, match='migration required'):
        state.commit(db, before, previous=state.read_cached(db))
    assert storage.migrate(db)
    assert state.read(db) == before
    pristine = db.read_bytes()
    assert storage.migrate(db) is False
    assert db.read_bytes() == pristine


def test_only_changed_record_is_rewritten(tmp_path, snapshot):
    db = tmp_path / 'db'
    state.commit(db, snapshot, previous=state.read_cached(db))
    before = rows(db)
    after = deepcopy(snapshot)
    after['sources']['binutils']['version'] = 'next'
    after['generation'] += 1
    result = state.commit(db, after, previous=state.read_cached(db))
    changed = [key for key, value in rows(db).items() if before[key] != value]
    assert changed == [('sources', 'binutils', '')]
    assert result['changed_records'] == 1
    assert state.read(db) == after


def test_cached_read_reuses_unmodified_records_and_handles_deletion(tmp_path, snapshot):
    db = tmp_path / 'db'
    state.commit(db, snapshot, previous=state.read_cached(db))
    first, revision = state.read_cached(db)
    changed = deepcopy(snapshot)
    changed['sources']['binutils']['version'] = 'next'
    changed['sources'].pop('foo3')
    state.commit(db, changed, previous=state.read_cached(db))
    second, following = state.read_cached(db, (first, revision))
    assert second == changed and following != revision
    assert second['sources']['foo4'] is first['sources']['foo4']
    assert second['sources']['binutils'] is not first['sources']['binutils']
    assert first == snapshot


def test_cached_read_decodes_only_changed_rows_and_header(tmp_path, snapshot, monkeypatch):
    db = tmp_path / 'db'
    state.commit(db, snapshot, previous=state.read_cached(db))
    previous = state.read_cached(db)
    snapshot['sources']['binutils']['version'] = 'next'
    state.commit(db, snapshot, previous=state.read_cached(db))
    loads, decoded = storage.json.loads, []
    def record(text):
        decoded.append(text)
        return loads(text)
    monkeypatch.setattr(storage.json, 'loads', record)
    assert state.read_cached(db, previous)[0] == snapshot
    assert len(decoded) == 2


def test_empty_and_absent_collections_round_trip(tmp_path):
    for i, extra in enumerate(({}, {'monitors': {}}, {'monitors': {'widget': {}}})):
        value = {**state.empty(), **extra}
        db = tmp_path / str(i)
        state.commit(db, value, previous=state.read_cached(db))
        assert state.read(db) == value


def test_monitor_write_does_not_materialize_unchanged_build_heartbeat(tmp_path, snapshot):
    db = tmp_path / 'db'
    snapshot['components']['builds'] = state.success({}, {}, state.utcnow())
    state.commit(db, snapshot, previous=state.read_cached(db))
    before = rows(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('UPDATE snapshot_clock SET build_checked_at=?', (state.utcnow(),))
    updated = state.read(db)
    updated['sources']['binutils']['version'] = 'next'
    result = state.commit(db, updated, previous=state.read_cached(db))
    assert result['changed_records'] == 1
    assert state.read(db) == updated
    assert all(value == rows(db)[key] for key, value in before.items() if key[0] == 'builds')


def test_failed_build_does_not_inherit_shared_success_clock(tmp_path, snapshot):
    db = tmp_path / 'db'
    snapshot['components']['builds'] = state.success({}, {}, state.utcnow())
    state.commit(db, snapshot, previous=state.read_cached(db))
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('UPDATE snapshot_clock SET build_checked_at=?', (state.utcnow(),))
    updated = state.read(db)
    updated['builds']['binutils']['rva23']['error'] = 'timeout'
    state.commit(db, updated, previous=state.read_cached(db))
    assert state.read(db) == updated
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute('SELECT build_checked_at FROM snapshot_clock').fetchone() == (None,)


def test_unknown_storage_version_is_never_overwritten(tmp_path, snapshot):
    db = tmp_path / 'db'
    state.commit(db, snapshot, previous=state.read_cached(db))
    with closing(sqlite3.connect(db)) as conn:
        conn.execute('PRAGMA user_version=999')
    before = db.read_bytes()
    for operation in (state.read, storage.migrate):
        with pytest.raises(ValueError, match='unsupported'):
            operation(db)
    with pytest.raises(ValueError, match='migration required'):
        state.commit(db, snapshot)
    assert db.read_bytes() == before


def test_migration_rolls_back_ddl_and_rows_on_failure(tmp_path, snapshot, monkeypatch):
    db = tmp_path / 'db'
    legacy(db, snapshot)
    original = db.read_bytes()
    write = storage._write
    def fail(conn, header, records, snapshot):
        write(conn, header, records, snapshot)
        raise OSError('interrupted migration')
    monkeypatch.setattr(storage, '_write', fail)
    with pytest.raises(OSError, match='interrupted'):
        storage.migrate(db)
    assert state.read(db) == snapshot
    assert db.read_bytes() == original


def test_incremental_commit_checks_all_payloads_but_writes_only_changed_record(tmp_path, snapshot, monkeypatch):
    db = tmp_path / 'db'
    state.commit(db, snapshot, previous=state.read_cached(db))
    previous = state.read_cached(db)
    changed = deepcopy(previous[0])
    changed['sources']['binutils']['version'] = 'next'
    encoded, encode = [], storage.encode
    def record(value):
        encoded.append(value)
        return encode(value)
    monkeypatch.setattr(storage, 'encode', record)
    result = state.commit(db, changed, previous=previous)
    assert result['changed_records'] == 1 and len(encoded) == len(rows(db)) + 1
    assert state.read(db) == changed


@pytest.mark.parametrize('change', ['payload', 'heartbeat'])
def test_stale_incremental_base_is_rejected_without_overwriting(tmp_path, snapshot, change):
    db = tmp_path / 'db'
    state.commit(db, snapshot, previous=state.read_cached(db))
    previous = state.read_cached(db)
    if change == 'payload':
        newer = deepcopy(snapshot)
        newer['sources']['binutils']['version'] = 'newer'
        state.commit(db, newer, previous=state.read_cached(db))
    else:
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE snapshot_clock SET build_checked_at='2026-01-01T00:00:00+00:00'")
    before = db.read_bytes()
    with pytest.raises(ValueError, match='changed since read'):
        state.commit(db, snapshot, previous=previous)
    assert db.read_bytes() == before


@pytest.mark.parametrize('value', [
    {1: 'integer', '1': 'string'}, {'nested': {1: 'value'}},
    {'tuple': (1, 2)}, {'nan': float('nan')}, {'infinite': float('inf')},
])
def test_non_json_values_are_rejected_before_database_write(tmp_path, value):
    db = tmp_path / 'db'
    original = state.empty()
    state.commit(db, original, previous=state.read_cached(db))
    before = db.read_bytes()
    invalid = {**original, 'tracks': value}
    with pytest.raises(ValueError):
        state.commit(db, invalid, previous=state.read_cached(db))
    assert db.read_bytes() == before


@pytest.mark.parametrize('section,subject,slot', [
    ('tracks', 'widget', 'unexpected'), ('monitors', 'empty', 'security'),
])
def test_reader_rejects_inconsistent_record_shape(tmp_path, section, subject, slot):
    db = tmp_path / 'db'
    state.commit(db, {**state.empty(), 'monitors': {'empty': {}}}, previous=state.read_cached(db))
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('INSERT INTO snapshot_records VALUES (?, ?, ?, ?, ?, ?)',
                     (section, subject, slot, '{}', 'digest', 'revision'))
    with pytest.raises(ValueError, match='collection shape'):
        state.read(db)


def test_string_enum_values_round_trip(tmp_path):
    from tracker.monitors.issues import Issue
    snapshot = {**state.empty(), 'tracks': {'widget': {'issue': Issue.YANKED}}}
    db = tmp_path / 'db'
    state.commit(db, snapshot, previous=state.read_cached(db))
    assert state.read(db) == snapshot


@pytest.mark.parametrize('shared', [False, True])
def test_mutated_read_base_does_not_drop_updates(tmp_path, shared):
    db = tmp_path / 'db'
    state.commit(db, {**state.empty(), 'tracks': {'widget': {'version': '1'}}}, previous=state.read_cached(db))
    previous = state.read_cached(db)
    changed = dict(previous[0]) if shared else previous[0]
    changed['tracks']['widget']['version'] = '2'
    result = state.commit(db, changed, previous=previous)
    assert result['changed_records'] == 1
    assert state.read(db)['tracks']['widget']['version'] == '2'


def test_existing_database_requires_an_explicit_base(tmp_path):
    db = tmp_path / 'db'
    original = state.empty()
    state.commit(db, original)
    before = db.read_bytes()
    with pytest.raises(ValueError, match='changed since read'):
        state.commit(db, {**original, 'generation': 1})
    assert db.read_bytes() == before


def test_two_initializers_cannot_replace_each_other(tmp_path):
    db = tmp_path / 'db'
    cold = state.read_cached(db)
    state.commit(db, state.empty(), previous=cold)
    with pytest.raises(ValueError, match='changed since read'):
        state.commit(db, {**state.empty(), 'generation': 1}, previous=cold)
    assert state.read(db)['generation'] == 0


def test_monitor_commit_changes_only_owned_rows_and_keeps_clock(tmp_path, monkeypatch):
    db = tmp_path / 'snapshot.db'
    initial = {**state.empty(), 'generation': 1, 'builds': {'widget': {'target': {'version': '1'}}},
               'components': {'builds': {}}, 'tracks': {'widget': {'version': '2'}},
               'monitors': {'widget': {'changed': {'value': True}, 'same': {'value': 'same'}, 'removed': {}},
                            'gone': {'security': {}}}}
    state.commit(db, initial)
    stamp = '2026-12-01T00:00:00+00:00'
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('UPDATE snapshot_clock SET build_checked_at=?', (stamp,))
    previous = state.read_cached(db)
    before = rows(db)
    actual_encode = state.storage.encode
    dumps = []
    def record(value):
        dumps.append(value)
        return actual_encode(value)
    monkeypatch.setattr(state.storage, 'encode', record)
    for name in ('pack', '_preserve_clock'):
        monkeypatch.setattr(state.storage, name, lambda *a: pytest.fail('monitor commit used the full path'))
    desired = {'widget': {'changed': {'value': 1}, 'same': {'value': 'same'}}, 'empty': {}}
    published = state.commit_monitors(db, {'monitors': desired}, previous=previous)
    after = rows(db)
    assert len(dumps) == 2  # One changed fact and the snapshot header.
    assert dumps[0] == {'value': 1}
    assert after['monitors', 'widget', 'same'] == before['monitors', 'widget', 'same']
    assert ('monitors', 'widget', 'removed') not in after and ('monitors', 'gone', 'security') not in after
    assert {k: v for k, v in after.items() if k[0] != 'monitors'} == {
        k: v for k, v in before.items() if k[0] != 'monitors'}
    fresh, revision = state.read_cached(db)
    cached, _ = state.read_cached(db, previous)
    assert fresh == cached == published
    assert type(fresh['monitors']['widget']['changed']['value']) is int
    assert revision.build_stamp == stamp and revision.token != previous[1].token
    assert fresh['builds']['widget']['target']['fetched_at'] == stamp


def test_monitor_commit_rejects_stale_clock_and_rolls_back_failure(tmp_path, monkeypatch):
    db = tmp_path / 'snapshot.db'
    state.commit(db, {**state.empty(), 'generation': 1})
    stale = state.read_cached(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('UPDATE snapshot_clock SET build_checked_at=?', ('2026-12-01T00:00:00+00:00',))
    # Keep the test independent of the build projection overlay for this empty snapshot.
    raw, revision, _ = state.storage.read(db)
    update = {'monitors': {'widget': {'security': {'finding': True}}}}
    with pytest.raises(ValueError, match='changed since read'):
        state.commit_monitors(db, update, previous=stale)
    before = db.read_bytes()
    publish = state.storage._publish
    def interrupt(*a):
        publish(*a)
        raise RuntimeError('fixture interruption')
    monkeypatch.setattr(state.storage, '_publish', interrupt)
    with pytest.raises(RuntimeError, match='fixture interruption'):
        state.commit_monitors(db, update, previous=(raw, revision))
    assert db.read_bytes() == before
    with pytest.raises(ValueError, match='ownership'):
        state.commit_monitors(db, {**update, 'builds': {}}, previous=(raw, revision))


def test_upstream_commit_matches_full_write_without_rewriting_other_rows(tmp_path, monkeypatch):
    db = tmp_path / 'delta.db'
    reference = tmp_path / 'reference.db'
    initial = {**state.empty(), 'generation': 1,
               'builds': {'widget': {'target': {'version': '1'}}},
               'components': {'builds': {}, 'nvchecker': {'error': 'old'}},
               'tracks': {'widget': {'version': '2'}, 'keep': {}, 'removed': {}}}
    stamp = '2026-12-01T00:00:00+00:00'
    for path in (db, reference):
        state.commit(path, initial)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute('UPDATE snapshot_clock SET build_checked_at=?', (stamp,))
    fields = {'tracks': {'widget': {'version': '3'}, 'keep': {}}, 'native_ids': ['widget', 'keep']}
    components = {'nvchecker': {'error': None}}
    ref = state.read_cached(reference)
    expected = state.merge(ref[0], 'upstreams', fields, components)
    state.commit(reference, expected, previous=ref)
    before = rows(db)
    base = state.read_cached(db)
    for name in ('pack', '_preserve_clock'):
        monkeypatch.setattr(storage, name, lambda *a: pytest.fail('upstream commit used the full path'))
    with pytest.raises(ValueError, match='ownership'):
        state.commit_upstreams(db, fields, {'builds': {}}, previous=base)
    result = state.commit_upstreams(db, fields, components, previous=base)
    after = rows(db)
    assert after.keys() == before.keys() - {('tracks', 'removed', '')}
    updated = {('tracks', 'widget', ''), ('components', 'nvchecker', '')}
    assert {key for key in after if after[key] != before[key]} == updated
    cached, revision = state.read_cached(db, base)
    assert cached == state.read(db) == result == state.read(reference) == expected
    assert revision.build_stamp == stamp
    with pytest.raises(ValueError, match='changed since read'):
        state.commit_upstreams(db, fields, components, previous=base)
