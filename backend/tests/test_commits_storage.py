"""Commit collections are phase-owned rows; format upgrades stay explicit and atomic."""
import json
import runpy
import sqlite3
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest

from tests.helpers.storage import legacy, rows
from tracker import state, storage

COLLECTIONS = ('commits_records', 'commits_scans', 'commits_evidence', 'commits_batches')
REPOSITORY = 'openruyi/lookout'
OID = 'a' * 40
STAMP = '2030-01-02T03:04:05+00:00'


@pytest.fixture
def commits_snapshot(snapshot):
    for section in COLLECTIONS:
        subject = REPOSITORY if section in ('commits_records', 'commits_scans') else 'binutils'
        snapshot[section] = {subject: {OID: {'subject': 'first'}, 'b' * 40: {'subject': 'second'}}}
    snapshot['components']['commits:' + REPOSITORY] = state.success({}, {}, STAMP)
    return snapshot


def old_database(db, snapshot, version, stamp=STAMP):
    if version == 0:
        legacy(db, snapshot, stamp)
        return
    # Formats 2 and 3 use the same rows for pre-commits collections.
    state.commit(db, snapshot)
    with closing(sqlite3.connect(db)) as conn, conn:
        header = json.loads(conn.execute('SELECT payload FROM snapshot').fetchone()[0])
        header['storage'] = version
        conn.execute('UPDATE snapshot SET payload=?', (json.dumps(header),))
        conn.execute('UPDATE snapshot_clock SET revision=?, build_checked_at=?', ('old', stamp))
        conn.execute(f'PRAGMA user_version={version}')


def fail_after_version_update(monkeypatch):
    connect = sqlite3.connect
    mutations = []

    class Connection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            result = super().execute(sql, *args, **kwargs)
            if sql == 'PRAGMA user_version=4':
                mutations.append(sql)
                raise sqlite3.OperationalError('injected failure after migration writes')
            return result

    def open_connection(*args, **kwargs):
        return connect(*args, factory=Connection, **kwargs)

    monkeypatch.setattr(storage.sqlite3, 'connect', open_connection)
    return mutations


@pytest.mark.parametrize('section', COLLECTIONS)
@pytest.mark.parametrize('values', [{}, {'empty-subject': {}}])
def test_empty_commit_collections_round_trip_as_depth_two(tmp_path, section, values):
    db = tmp_path / 'db'
    snapshot = {**state.empty(), section: values}
    state.commit(db, snapshot)
    assert state.read(db) == snapshot and not rows(db)


def test_commit_rows_use_repository_or_package_and_individual_slot(tmp_path, commits_snapshot):
    assert storage.FORMAT == 4 and commits_snapshot['schema'] == 1
    db = tmp_path / 'db'
    state.commit(db, commits_snapshot)
    expected = {(section, subject, slot) for section in COLLECTIONS
                for subject, slots in commits_snapshot[section].items() for slot in slots}
    assert {key for key in rows(db) if key[0] in COLLECTIONS} == expected
    assert state.read(db) == commits_snapshot


@pytest.mark.parametrize('section', COLLECTIONS)
@pytest.mark.parametrize('values', [[], {'subject': []}])
def test_commit_collections_reject_non_mapping_shape(section, values):
    with pytest.raises(ValueError, match='not a mapping'):
        storage.pack({**state.empty(), section: values})


@pytest.mark.parametrize('section', COLLECTIONS)
def test_incremental_commit_reuses_rows_and_preserves_empty_sections(tmp_path, commits_snapshot, monkeypatch, section):
    db = tmp_path / 'db'
    state.commit(db, commits_snapshot)
    before_rows = rows(db)
    previous = state.read_cached(db)
    changed = deepcopy(previous[0])
    subject = next(iter(changed[section]))
    slot, unchanged = changed[section][subject]
    changed[section][subject][slot]['extra'] = 'updated'
    changed['generation'] += 1
    encoded, encode = [], storage.encode

    def record(value):
        encoded.append(value)
        return encode(value)

    monkeypatch.setattr(storage, 'encode', record)
    fields = {name: changed[name] for name in COLLECTIONS}
    components = {key: value for key, value in changed['components'].items() if key.startswith('commits:')}
    result = state.commit_evidence(db, fields, components, previous=previous)
    assert result == changed
    assert len(encoded) == 2 and encoded[0] == changed[section][subject][slot]
    assert [key for key, value in rows(db).items() if before_rows[key] != value] == [(section, subject, slot)]
    observed, revision = state.read_cached(db, previous)
    assert observed == changed and revision != previous[1]
    assert observed[section][subject][unchanged] is previous[0][section][subject][unchanged]
    assert previous[0] == commits_snapshot

    fields[section][subject].clear()
    empty = state.commit_evidence(db, fields, components, previous=(observed, revision))
    assert empty[section] == {subject: {}}
    assert state.read_cached(db, (observed, revision))[0] == empty
    assert not any(key[0] == section for key in rows(db))


def test_commits_write_preserves_build_heartbeat_and_clock_rewind(tmp_path, commits_snapshot):
    db = tmp_path / 'db'
    state.commit(db, commits_snapshot)
    before = rows(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('UPDATE snapshot_clock SET build_checked_at=?', (STAMP,))
    previous = state.read_cached(db)
    changed = deepcopy(previous[0])
    changed['commits_records'][REPOSITORY][OID]['subject'] = 'updated'
    result = state.commit(db, changed, previous=previous)
    assert result['changed_records'] == 1
    following = state.read_cached(db, previous)
    assert following[0] == changed
    assert all(rows(db)[key] == value for key, value in before.items() if key[0] == 'builds')
    with closing(sqlite3.connect(db)) as conn, conn:
        assert conn.execute('SELECT build_checked_at FROM snapshot_clock').fetchone() == (STAMP,)
        conn.execute('UPDATE snapshot_clock SET build_checked_at=NULL')
    rewound = state.read_cached(db, following)
    assert rewound[0]['builds'] == commits_snapshot['builds']
    assert rewound[0]['commits_records'][REPOSITORY][OID] is following[0]['commits_records'][REPOSITORY][OID]
    assert following[0]['builds']['binutils']['rva23']['fetched_at'] == STAMP


def test_evidence_publication_checks_ownership_and_stale_writes(tmp_path, commits_snapshot):
    db = tmp_path / 'db'
    fields = {key: commits_snapshot[key] for key in COLLECTIONS}
    components = {'commits:example': {'error': None}}
    initial = state.read_cached(db)
    saved = state.commit_evidence(db, fields, components, previous=initial)
    previous = state.read_cached(db)
    assert saved == previous[0]
    with pytest.raises(ValueError, match='field ownership'):
        state.commit_evidence(db, {**fields, 'tracks': {}}, components, previous=previous)
    with pytest.raises(ValueError, match='component ownership'):
        state.commit_evidence(db, fields, {'builds': {}}, previous=previous)
    updated = state.commit_evidence(db, fields, {}, previous=previous)
    assert 'commits:example' not in updated['components']
    with pytest.raises(ValueError, match='changed since read'):
        state.commit_evidence(db, fields, {'commits:new': {}}, previous=previous)
    assert state.read(db) == updated


def test_commit_phase_ownership():
    assert state.PHASE_FIELDS['commits'] == frozenset(COLLECTIONS)
    for phase, fields in state.PHASE_FIELDS.items():
        if phase != 'commits':
            assert not fields.intersection(COLLECTIONS)
            assert not state.owns_component(phase, 'commits:' + REPOSITORY)
    assert state.owns_component('commits', 'commits:package:binutils')
    for key in ('commits', 'commits-other', 'github:' + REPOSITORY, 'builds', 'spec_git'):
        with pytest.raises(ValueError, match='component ownership'):
            state.merge(state.empty(), 'commits', {}, {key: {}})


@pytest.mark.parametrize('version', [0, 2, 3])
def test_explicit_upgrade_preserves_observations_clock_and_rows(tmp_path, snapshot, version):
    snapshot.update(monitors={'binutils': {'upstream': {'error': 'offline'}}},
                    github_items={REPOSITORY: {'7': {'title': 'old item'}}},
                    github_links={'binutils': {'7': {'repository': REPOSITORY}}})
    db = tmp_path / 'db'
    old_database(db, snapshot, version)
    previous = state.read_cached(db)
    before_rows = rows(db) if version else None
    original = db.read_bytes()
    assert state.read_cached(db, previous)[0] == previous[0]
    for incremental in (None, previous):
        with pytest.raises(ValueError, match='migration required'):
            state.commit(db, previous[0], previous=incremental)
        assert db.read_bytes() == original
    assert storage.migrate(db) is True
    observed = state.read_cached(db, previous)
    assert observed[0] == previous[0] and observed[1] != previous[1]
    assert not set(COLLECTIONS) & observed[0].keys()
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute('PRAGMA user_version').fetchone() == (4,)
        assert conn.execute('SELECT build_checked_at FROM snapshot_clock').fetchone() == (STAMP,)
        assert conn.execute('PRAGMA journal_mode').fetchone() == ('delete',)
    if before_rows is not None:
        assert rows(db) == before_rows
    pristine = db.read_bytes()
    assert storage.migrate(db) is False and db.read_bytes() == pristine
    changed = state.merge(observed[0], 'commits', {section: {} for section in COLLECTIONS})
    state.commit(db, changed, previous=observed)
    assert state.read(db) == changed


@pytest.mark.parametrize('version', [2, 3])
@pytest.mark.parametrize('section', [*COLLECTIONS, 'future_collection'])
def test_old_row_formats_reject_unknown_collections_without_mutation(tmp_path, snapshot, version, section):
    db = tmp_path / 'db'
    old_database(db, snapshot, version)
    with closing(sqlite3.connect(db)) as conn, conn:
        header = json.loads(conn.execute('SELECT payload FROM snapshot').fetchone()[0])
        header['sections'][section] = []
        conn.execute('UPDATE snapshot SET payload=?', (json.dumps(header),))
    original = db.read_bytes()
    for operation in (state.read, storage.migrate):
        with pytest.raises(ValueError, match='collections'):
            operation(db)
        assert db.read_bytes() == original


@pytest.mark.parametrize('version', [0, 2, 3])
def test_failed_upgrade_rolls_back_and_keeps_verified_backup(tmp_path, snapshot, monkeypatch, capsys, version):
    db = tmp_path / 'db'
    old_database(db, snapshot, version)
    observed = state.read(db)
    original = db.read_bytes()
    backup = tmp_path / 'backup'
    main = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'deploy/migrate-state.py'))['main']
    with monkeypatch.context() as patch:
        mutations = fail_after_version_update(patch)
        assert main(['--db', str(db), '--backup', str(backup)]) == 2
    assert 'injected failure' in capsys.readouterr().err
    assert mutations == ['PRAGMA user_version=4']
    assert db.read_bytes() == original and state.read(db) == state.read(backup) == observed
    assert not list(tmp_path.glob('.snapshot-*'))
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute('PRAGMA user_version').fetchone() == (version,)
        assert conn.execute('SELECT revision, build_checked_at FROM snapshot_clock').fetchone() == ('old', STAMP)
        assert conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
        if version == 0:
            assert conn.execute("SELECT name FROM sqlite_master WHERE name='snapshot_records'").fetchall() == []
    assert not Path(str(db) + '-journal').exists()
    assert storage.migrate(db) is True and state.read(db) == observed


@pytest.mark.parametrize('version', [0, 2, 3])
def test_migration_cli_recognizes_old_formats_and_preserves_backup(tmp_path, snapshot, capsys, version):
    db, backup = tmp_path / 'db', tmp_path / 'backup'
    old_database(db, snapshot, version)
    observed = state.read(db)
    main = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'deploy/migrate-state.py'))['main']
    args = ['--db', str(db), '--backup', str(backup)]
    assert main(args) == 0
    assert capsys.readouterr().out == 'migrated\n'
    assert state.read(db) == state.read(backup) == observed
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute('PRAGMA user_version').fetchone() == (4,)
    with closing(sqlite3.connect(backup)) as conn:
        assert conn.execute('PRAGMA user_version').fetchone() == (version,)
    pristine, backup_bytes = db.read_bytes(), backup.read_bytes()
    assert main(args) == 0
    assert capsys.readouterr().out == 'unchanged\n'
    assert db.read_bytes() == pristine and backup.read_bytes() == backup_bytes
