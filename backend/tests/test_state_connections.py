"""Writer transactions commit/rollback before explicitly closing their connection."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tracker import state, storage


class StateConnectionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / 'snapshot.db'
        self.snapshot = state.empty()
        self.snapshot.update(inventory={'widget': 'widget'}, targets=[{'id': 'target'}])
        self.snapshot['builds'] = {'widget': {'target': state.success(
            {}, {'raw_status': 'succeeded'}, '2026-09-25T00:00:00+00:00')}}
        self.snapshot['components']['builds'] = state.success({}, {}, '2026-09-25T00:00:00+00:00')
        state.commit(self.db, self.snapshot)
        self.previous = state.read_cached(self.db)

    def record_connections(self, fail_sql=None):
        connections = []

        class Connection(sqlite3.Connection):
            closed = False

            def execute(self, sql, *args, **kwargs):
                if fail_sql and sql.startswith(fail_sql):
                    raise sqlite3.OperationalError('injected database failure')
                return super().execute(sql, *args, **kwargs)

            def close(self):
                self.closed = True
                super().close()

        connect = sqlite3.connect

        def open_connection(*args, **kwargs):
            connection = connect(*args, factory=Connection, **kwargs)
            connection.statements = []
            connection.set_trace_callback(connection.statements.append)
            connections.append(connection)
            return connection

        return connections, patch.object(state.sqlite3, 'connect', open_connection)

    def assert_closed(self, connections):
        self.assertEqual(len(connections), 1)
        self.assertTrue(connections[0].closed)
        with self.assertRaises(sqlite3.ProgrammingError):
            connections[0].execute('SELECT 1')

    def assert_regular_write(self, connections):
        self.assert_closed(connections)
        connection = connections[0]
        statements = connection.statements
        self.assertEqual(statements[:3], ['PRAGMA synchronous=FULL', 'PRAGMA trusted_schema=OFF', 'BEGIN IMMEDIATE'])
        self.assertEqual(statements[-1], 'COMMIT')
        self.assertFalse(any(sql.startswith(('CREATE TABLE', 'PRAGMA journal_mode=', 'PRAGMA user_version='))
                             for sql in statements))

    def heartbeat(self):
        stamp = '2026-09-25T00:01:00+00:00'
        patches = {'widget': {'target': state.success({}, {'raw_status': 'succeeded'}, stamp)}}
        component = state.success({}, {}, stamp)
        return state.commit_build_heartbeat(self.db, self.snapshot, patches, component, revision=self.previous[1])

    def test_snapshot_commit_closes_after_committing(self):
        changed = {**self.snapshot, 'generation': 7}
        connections, recording = self.record_connections()
        with recording:
            state.commit(self.db, changed, previous=self.previous)
        self.assert_regular_write(connections)
        self.assertEqual(state.read(self.db), changed)

    def test_missing_database_is_a_cold_start_without_creating_it(self):
        missing = self.db.parent / 'missing.db'
        self.assertEqual(state.read_cached(missing), (state.empty(), None))
        self.assertFalse(missing.exists())

    def test_existing_database_requires_a_snapshot_row(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('DELETE FROM snapshot')
        before = self.db.read_bytes()
        connections, recording = self.record_connections()
        with recording, self.assertRaisesRegex(ValueError, 'snapshot row is missing'):
            state.read(self.db)
        self.assert_closed(connections)
        self.assertEqual(self.db.read_bytes(), before)

    def test_invalid_snapshot_envelope_is_rejected_without_writing(self):
        for payload in ([], None, {**self.snapshot, 'schema': 2},
                        {**self.snapshot, 'schema': True},
                        {**self.snapshot, 'generation': True},
                        {**self.snapshot, 'generation': -1},
                        {**self.snapshot, 'generation': '1'}):
            with self.subTest(payload=payload):
                with closing(sqlite3.connect(self.db)) as conn, conn:
                    conn.execute('UPDATE snapshot SET payload=? WHERE id=1', (json.dumps(payload),))
                before = self.db.read_bytes()
                with self.assertRaisesRegex(ValueError, 'snapshot payload is invalid'):
                    state.read(self.db)
                self.assertEqual(self.db.read_bytes(), before)

    def test_snapshot_commit_closes_and_rolls_back_on_error(self):
        changed = {**self.snapshot, 'generation': 7}
        connections, recording = self.record_connections('INSERT OR REPLACE INTO snapshot_clock')
        with recording, self.assertRaises(sqlite3.OperationalError):
            state.commit(self.db, changed, previous=self.previous)
        self.assert_closed(connections)
        self.assertEqual(connections[0].statements[-1], 'ROLLBACK')
        self.assertEqual(state.read(self.db), self.snapshot)

    def test_heartbeat_closes_after_committing(self):
        connections, recording = self.record_connections()
        with recording:
            self.assertTrue(self.heartbeat())
        self.assert_regular_write(connections)
        actual = state.read(self.db)
        self.assertEqual(actual['components']['builds']['fetched_at'], '2026-09-25T00:01:00+00:00')
        self.assertEqual(actual['generation'], self.snapshot['generation'])

    def test_heartbeat_closes_when_schema_is_incomplete(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('DROP TABLE snapshot_clock')
        connections, recording = self.record_connections()
        before = self.db.read_bytes()
        with recording, self.assertRaises((sqlite3.OperationalError, ValueError)):
            self.heartbeat()
        self.assert_closed(connections)
        self.assertEqual(self.db.read_bytes(), before)

    def test_heartbeat_closes_when_clock_row_is_absent(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('DELETE FROM snapshot_clock')
        connections, recording = self.record_connections()
        before = self.db.read_bytes()
        with recording, self.assertRaises((sqlite3.OperationalError, ValueError)):
            self.heartbeat()
        self.assert_closed(connections)
        self.assertEqual(self.db.read_bytes(), before)

    def test_heartbeat_closes_on_database_error(self):
        connections, recording = self.record_connections('UPDATE snapshot_clock')
        with recording, self.assertRaises(sqlite3.OperationalError):
            self.heartbeat()
        self.assert_closed(connections)
        self.assertEqual(state.read(self.db), self.snapshot)

    def test_rejected_heartbeat_opens_no_connection(self):
        before = deepcopy(self.snapshot)
        connections, recording = self.record_connections()
        with recording:
            self.assertFalse(state.commit_build_heartbeat(self.db, self.snapshot, {}, {'error': 'offline'}, revision=self.previous[1]))
        self.assertEqual(connections, [])
        self.assertEqual(self.snapshot, before)

    def test_stale_heartbeat_cannot_relabel_newer_observations(self):
        changed = deepcopy(self.snapshot)
        changed['builds']['widget']['target']['raw_status'] = 'failed'
        state.commit(self.db, changed, previous=self.previous)
        before = self.db.read_bytes()
        with self.assertRaisesRegex(ValueError, 'stale heartbeat'):
            self.heartbeat()
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(state.read(self.db), changed)

    def test_decode_does_not_block_writer_or_mix_snapshot_revisions(self):
        _, revision = state.read_cached(self.db)
        changed = {**self.snapshot, 'generation': 7}
        body = storage.pack(changed)[0]
        decode = json.loads

        def decode_while_writer_commits(payload):
            # A second real connection must commit before decoding completes.
            # timeout=0 makes a retained reader lock fail, without timing races.
            with closing(sqlite3.connect(self.db, timeout=0)) as conn, conn:
                conn.execute('UPDATE snapshot SET payload=? WHERE id=1', (body,))
                conn.execute("UPDATE snapshot_clock SET revision='next-fixture' WHERE id=1")
            return decode(payload)

        with patch.object(state.json, 'loads', decode_while_writer_commits):
            observed = state.read_cached(self.db)
        self.assertEqual(observed, (self.snapshot, revision))
        self.assertEqual(state.read_cached(self.db)[0], changed)
        self.assertEqual(state.read_cached(self.db)[1].token, 'next-fixture')


if __name__ == '__main__':
    unittest.main()
