"""SQLite row storage; public snapshots are assembled views, not database blobs."""
import hashlib
import json
import math
import sqlite3
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

type Snapshot = dict[str, Any]


FORMAT = 4
# Collection shape, not provider identity. Older row formats reject new collections.
LEGACY_DEPTH = dict(sources=1, tracks=1, specs=1, inventory=1, index=1, components=1,
                    builds=2, monitors=2, github_items=2, github_links=2)
DEPTH = dict(LEGACY_DEPTH, commits_records=2, commits_scans=2, commits_evidence=2, commits_batches=2)


@dataclass(frozen=True)
class Revision:
    token: str
    rows: dict = field(default_factory=dict, compare=False, repr=False)
    build_stamp: str | None = field(default=None, compare=False)


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))


def validate(snapshot) -> Snapshot:
    if (not isinstance(snapshot, dict) or type(snapshot.get('schema')) is not int
            or snapshot['schema'] != 1 or type(snapshot.get('generation')) is not int
            or snapshot['generation'] < 0):
        raise ValueError('snapshot payload is invalid')
    return snapshot


def validate_json(value):
    """Reject lossy JSON values and ambiguous object keys."""
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError('snapshot object keys must be strings')
            validate_json(item)
    elif isinstance(value, list):
        for item in value:
            validate_json(item)
    elif value is not None and not isinstance(value, (str, bool, int, float)):
        raise ValueError('snapshot contains a non-JSON value')
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError('snapshot contains a non-finite number')


def pack(snapshot):
    validate(snapshot)
    try:
        validate_json(snapshot)
    except RecursionError:
        raise ValueError('snapshot is cyclic or too deeply nested') from None
    metadata = {key: value for key, value in snapshot.items() if key not in DEPTH}
    sections, records = {}, {}
    for section, depth in DEPTH.items():
        if section not in snapshot:
            continue
        values = snapshot[section]
        if not isinstance(values, dict):
            raise ValueError('snapshot collection is not a mapping: ' + section)
        sections[section] = []
        for subject, value in values.items():
            if depth == 1:
                records[section, subject, ''] = encode(value)
            else:
                if not isinstance(value, dict):
                    raise ValueError('snapshot subject is not a mapping: ' + section)
                if not value:
                    sections[section].append(subject)
                for slot, observation in value.items():
                    records[section, subject, slot] = encode(observation)
    header = encode(dict(storage=FORMAT, snapshot=metadata, sections=sections))
    return header, records


def _unpack_header(header, version):
    if not isinstance(header, dict) or header.get('storage') != version:
        raise ValueError('snapshot payload is invalid')
    snapshot = validate(header.get('snapshot'))
    sections = header.get('sections')
    collections = DEPTH if version == FORMAT else LEGACY_DEPTH
    if not isinstance(sections, dict) or set(sections) - collections.keys():
        raise ValueError('snapshot collections are invalid')
    return snapshot, sections


def _create(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS snapshot (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS snapshot_clock (id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL, build_checked_at TEXT)')
    conn.execute('''CREATE TABLE IF NOT EXISTS snapshot_records (
        section TEXT NOT NULL, subject TEXT NOT NULL, slot TEXT NOT NULL,
        payload TEXT NOT NULL, digest TEXT NOT NULL, revision TEXT NOT NULL,
        PRIMARY KEY (section, subject, slot)) WITHOUT ROWID''')


def _preserve_clock(conn, records, snapshot):
    """Avoid materializing an unchanged OBS heartbeat during another phase's write."""
    clock = conn.execute('SELECT build_checked_at FROM snapshot_clock WHERE id=1').fetchone()
    if not clock or not clock[0]:
        return None
    stamp = clock[0]
    stamps = {'fetched_at', 'attempted_at'}
    builds = {('builds', name, target): fact for name, targets in snapshot.get('builds', {}).items()
              for target, fact in targets.items()}
    component = snapshot.get('components', {}).get('builds')
    if component is not None:
        builds['components', 'builds', ''] = component
    if (('components', 'builds', '') not in builds
            or any(fact.get('error') or any(fact.get(k) != stamp for k in stamps) for fact in builds.values())):
        return None
    for section, subject, slot, payload in conn.execute(
            "SELECT section, subject, slot, payload FROM snapshot_records "
            "WHERE section='builds' OR (section='components' AND subject='builds')"):
        key = section, subject, slot
        if key in builds:
            old = json.loads(payload)
            if {k: v for k, v in old.items() if k not in stamps} == {
                    k: v for k, v in builds[key].items() if k not in stamps}:
                records[key] = None
    return stamp


def _write(conn, header, records, snapshot):
    revision = uuid.uuid4().hex
    stamp = _preserve_clock(conn, records, snapshot)
    old = {tuple(row[:3]): row[3] for row in conn.execute(
        'SELECT section, subject, slot, digest FROM snapshot_records')}
    changed = []
    for key, payload in records.items():
        if payload is None:
            if key not in old:
                raise ValueError('unchanged record missing from database')
            continue
        digest = hashlib.sha256(payload.encode()).hexdigest()
        if old.get(key) != digest:
            changed.append((*key, payload, digest, revision))
    removed = old.keys() - records.keys()
    return _publish(conn, header, changed, removed, revision, stamp)


def _publish(conn, header, changed, removed, revision, stamp):
    conn.executemany('DELETE FROM snapshot_records WHERE section=? AND subject=? AND slot=?', removed)
    conn.executemany('''INSERT INTO snapshot_records (section, subject, slot, payload, digest, revision)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(section, subject, slot) DO UPDATE SET
        payload=excluded.payload, digest=excluded.digest, revision=excluded.revision''', changed)
    conn.execute('INSERT INTO snapshot VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload', (header,))
    conn.execute('INSERT OR REPLACE INTO snapshot_clock VALUES (1, ?, ?)', (revision, stamp))
    return dict(changed_records=len(changed), deleted_records=len(removed),
                serialized_bytes=len(header.encode()) + sum(len(row[3].encode()) for row in changed))


@contextmanager
def _write_transaction(db, *, create=False):
    uri = Path(db).resolve().as_uri() + ('?mode=rwc' if create else '?mode=rw')
    with closing(sqlite3.connect(uri, uri=True, timeout=10, autocommit=True)) as conn:
        conn.execute('PRAGMA synchronous=FULL')
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('BEGIN IMMEDIATE')
        try:
            yield conn
            conn.execute('COMMIT')
        except BaseException:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            raise


@contextmanager
def _transaction(db, previous):
    db = Path(db)
    db.parent.mkdir(parents=True, exist_ok=True)
    with _write_transaction(db, create=previous is None or previous[1] is None) as conn:
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        if version == 0 and not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='snapshot'").fetchone():
            _create(conn)
            conn.execute(f'PRAGMA user_version={FORMAT}')
        elif version != FORMAT:
            raise ValueError('database migration required; use deploy/migrate-state.py before starting collectors')
        clock = conn.execute('SELECT revision, build_checked_at FROM snapshot_clock WHERE id=1').fetchone()
        if version == FORMAT and clock is None:
            raise ValueError('snapshot clock row is missing')
        revision = previous[1] if previous is not None else None
        expected = (revision.token, revision.build_stamp) if revision else None
        if clock != expected:
            raise ValueError('snapshot changed since read; refusing stale incremental write')
        yield conn, clock


def update_build_clock(db, stamp, revision):
    with _write_transaction(db) as conn:
        updated = conn.execute(
            'UPDATE snapshot_clock SET build_checked_at=? WHERE id=1 AND revision=? AND build_checked_at IS ?',
            (stamp, revision.token, revision.build_stamp))
        if updated.rowcount != 1:
            raise ValueError('snapshot changed since read; refusing stale heartbeat')


def commit(db, snapshot, *, previous=None):
    header, records = pack(snapshot)
    with _transaction(db, previous) as (conn, _):
        return _write(conn, header, records, snapshot)


def _same_json(left, right):
    """Equality for stored values, including the JSON spelling of numeric types."""
    if left is right:
        return True
    if isinstance(left, str) and isinstance(right, str):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json(value, right[key]) for key, value in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json(a, b) for a, b in zip(left, right, strict=True))
    if isinstance(left, float) and left == right == 0:
        return math.copysign(1, left) == math.copysign(1, right)
    return left == right


def _section_delta(section, before, after, revision):
    if not isinstance(after, dict):
        raise ValueError('snapshot collection is not a mapping: ' + section)
    nested = DEPTH[section] == 2
    changed, removed, empty = [], [], []
    for subject, value in after.items():
        if not isinstance(subject, str) or (nested and not isinstance(value, dict)):
            raise ValueError('invalid snapshot subject: ' + section)
        if subject in before and value is before[subject]:
            if nested and not value:
                empty.append(subject)
            continue
        entries = value if nested else {'': value}
        prior = before.get(subject, {}) if nested else ({'': before[subject]} if subject in before else {})
        if nested and not entries:
            empty.append(subject)
        removed.extend((section, subject, slot) for slot in prior.keys() - entries.keys())
        for slot, fact in entries.items():
            if not isinstance(slot, str):
                raise ValueError('invalid snapshot slot: ' + section)
            if slot in prior and _same_json(fact, prior[slot]):
                continue
            validate_json(fact)
            payload = encode(fact)
            digest = hashlib.sha256(payload.encode()).hexdigest()
            changed.append((section, subject, slot, payload, digest, revision))
    for subject in before.keys() - after.keys():
        removed.extend((section, subject, slot) for slot in (before[subject] if nested else ('',)))
    return changed, removed, empty


def commit_sections(db, fields, *, previous):
    """Replace only supplied sections and metadata against a freshly read base."""
    base, expected = previous
    if expected is None:
        raise ValueError('incremental publication requires a prepared snapshot')
    revision = uuid.uuid4().hex
    changed, removed, sections, metadata = [], [], {}, {}
    for key, value in fields.items():
        if key not in DEPTH:
            metadata[key] = value
            continue
        puts, deletes, sections[key] = _section_delta(key, base.get(key, {}), value, revision)
        changed.extend(puts)
        removed.extend(deletes)
    validate_json(metadata)
    with _transaction(db, previous) as (conn, clock):
        saved = conn.execute('SELECT payload FROM snapshot WHERE id=1').fetchone()
        if saved is None or clock is None:
            raise ValueError('snapshot header or clock row is missing')
        header = json.loads(saved[0])
        if header.get('storage') != FORMAT:
            raise ValueError('snapshot payload is invalid')
        header['sections'].update(sections)
        header['snapshot'].update(metadata, generation=base['generation'] + 1)
        return _publish(conn, encode(header), changed, removed, revision, clock[1])


def read(db, previous: tuple[Snapshot, Revision | None] | None = None) -> tuple[Snapshot, Revision, str | None]:
    """Capture rows in one read transaction, then decode after releasing its lock."""
    with closing(sqlite3.connect(Path(db).resolve().as_uri() + '?mode=ro', uri=True, timeout=10,
                                 autocommit=True)) as conn:
        conn.execute('BEGIN')
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        if version not in (0, 2, 3, FORMAT):
            raise ValueError('unsupported database storage version')
        clock = conn.execute('SELECT revision, build_checked_at FROM snapshot_clock WHERE id=1').fetchone()
        if clock is None:
            raise ValueError('snapshot clock row is missing')
        token, stamp = clock
        prior = previous[1] if previous and isinstance(previous[1], Revision) else None
        clock_rewound = bool(prior and prior.build_stamp and (not stamp or stamp < prior.build_stamp))
        if previous is not None and prior and prior.token == token and not clock_rewound:
            return previous[0], Revision(token, prior.rows, stamp), stamp
        row = conn.execute('SELECT payload FROM snapshot WHERE id=1').fetchone()
        if row is None:
            raise ValueError('snapshot row is missing')
        revisions, payloads = {}, {}
        if version in (2, 3, FORMAT):
            if prior:
                revisions = {tuple(r[:3]): r[3] for r in conn.execute(
                    'SELECT section, subject, slot, revision FROM snapshot_records')}
                changed = [key for key, value in revisions.items() if prior.rows.get(key) != value
                           or clock_rewound and (key[0] == 'builds' or key[:2] == ('components', 'builds'))]
                for offset in range(0, len(changed), 200):
                    keys = changed[offset:offset + 200]
                    placeholders = ','.join('(?,?,?)' for _ in keys)
                    for r in conn.execute('SELECT section, subject, slot, payload FROM snapshot_records '
                                          f'WHERE (section,subject,slot) IN ({placeholders})',
                                          [part for key in keys for part in key]):
                        payloads[tuple(r[:3])] = r[3]
            else:
                for r in conn.execute('SELECT section, subject, slot, revision, payload FROM snapshot_records'):
                    revisions[tuple(r[:3])] = r[3]
                    payloads[tuple(r[:3])] = r[4]
    header = json.loads(row[0])
    if version == 0:
        validate(header)
        return header, Revision(token, build_stamp=stamp), stamp
    snapshot, sections = _unpack_header(header, version)
    for section, empty in sections.items():
        if (not isinstance(empty, list) or any(not isinstance(name, str) for name in empty)
                or len(empty) != len(set(empty)) or (DEPTH[section] == 1 and empty)):
            raise ValueError('snapshot empty subjects are invalid')
        snapshot[section] = {name: {} for name in empty}
    for key in revisions:
        section, subject, slot = key
        if section not in sections:
            raise ValueError('observation has no collection')
        if (DEPTH[section] == 1 and slot != '') or subject in sections[section]:
            raise ValueError('observation conflicts with collection shape')
        if key in payloads:
            value = json.loads(payloads[key])
        else:
            if previous is None:
                raise ValueError('unchanged observation requires a prior snapshot')
            value = previous[0][section][subject]
            if DEPTH[section] == 2:
                value = value[slot]
        if DEPTH[section] == 1:
            snapshot[section][subject] = value
        else:
            snapshot[section].setdefault(subject, {})[slot] = value
    return snapshot, Revision(token, revisions, stamp), stamp


def migrate(db):
    """Explicit, transactional conversion from formats 0, 2 and 3 to format 4.

    The caller must stop collectors and create a verified backup first. Readers
    can inspect the old format; ordinary writes never migrate it implicitly.
    """
    with _write_transaction(db) as conn:
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        if version == FORMAT:
            return False
        if version in (2, 3):
            row = conn.execute('SELECT payload FROM snapshot WHERE id=1').fetchone()
            clock = conn.execute('SELECT revision FROM snapshot_clock WHERE id=1').fetchone()
            if row is None or clock is None:
                raise ValueError('snapshot or clock row is missing')
            header = json.loads(row[0])
            _, sections = _unpack_header(header, version)
            if any(section not in sections for section, in conn.execute(
                    'SELECT DISTINCT section FROM snapshot_records')):
                raise ValueError('observation has no collection')
            header['storage'] = FORMAT
            conn.execute('UPDATE snapshot SET payload=? WHERE id=1', (encode(header),))
            conn.execute('UPDATE snapshot_clock SET revision=? WHERE id=1', (uuid.uuid4().hex,))
            conn.execute(f'PRAGMA user_version={FORMAT}')
            return True
        if version != 0:
            raise ValueError('unsupported database storage version')
        row = conn.execute('SELECT payload FROM snapshot WHERE id=1').fetchone()
        clock = conn.execute('SELECT revision, build_checked_at FROM snapshot_clock WHERE id=1').fetchone()
        if row is None or clock is None:
            raise ValueError('snapshot or clock row is missing')
        snapshot = json.loads(row[0])
        header, records = pack(snapshot)
        _create(conn)
        _write(conn, header, records, snapshot)
        conn.execute(f'PRAGMA user_version={FORMAT}')
        # Heartbeats are observations too; migration must not erase their time.
        conn.execute('UPDATE snapshot_clock SET build_checked_at=? WHERE id=1', (clock[1],))
        return True
