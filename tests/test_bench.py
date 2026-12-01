import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from subscription_handoff.__main__ import open_engine
from subscription_handoff.engine import Refused
from subscription_handoff.instrument import Instrument
from subscription_handoff.release import ReleaseDesk
from subscription_handoff.wire import Wire, pack


class BenchTests(unittest.TestCase):
    def test_dial_service_keeps_readings_and_real_dispatch_can_release_a_lot(self):
        with tempfile.TemporaryDirectory() as root, open_engine(':memory:') as journal:
            db = Path(root)

            def submit(receipt, op, **data):
                result = journal.apply({'id': receipt, 'op': op, 'data': data})
                self.assertTrue(result['ok'], result)
                return result

            submit('part', 'partition', partition='p')
            submit('f', 'filter', subscription='s', version=1, any=[{'kind': 'maintenance'}])
            submit('j', 'join', subscription='s', member='a')
            submit('a', 'assign', subscription='s', partition='p', member='a', version=1)
            # The work order carries the specimen's raw reading, not a
            # caller-supplied "observed" value for the release desk to trust.
            submit('pub', 'publish', partition='p', offset=1, headers={'kind': 'maintenance'},
                   payload={'lot': 'X', 'raw': 8, 'minimum': 3, 'maximum': 4})
            submit('seal', 'seal', partition='p', sealed=1)
            dispatch = submit('claim', 'claim', subscription='s', partition='p', offset=1, member='a', generation=1)
            wire = Wire(db / 'wire.sqlite', 4096)
            wire.send('order', pack('s', 'p', dispatch))
            bench = Instrument(db / 'bench.sqlite', gain=1, zero=4)
            old = bench.probe('reference-4', 4)
            self.assertEqual({'revision': 1, 'kind': 'reference', 'raw': 8}, old)
            self.assertEqual(8, bench.measure('specimen-x', 4)['raw'])
            self.assertEqual(6, bench.measure('specimen-y', 2)['raw'])
            with self.assertRaisesRegex(Refused, 'reference_socket_spent'):
                bench.probe('reference-0', 0)
            release = ReleaseDesk(db / 'desk.sqlite')
            # A raw caller number is no longer accepted as evidence.
            with self.assertRaises(TypeError):
                release.release(wire.receive('order'), 8)
            with self.assertRaisesRegex(Refused, 'specimen_reading_mismatch'):
                release.release(bench, wire.receive('order'), 'reference-4', 'specimen-y')
            issued = release.release(bench, wire.receive('order'), 'reference-4', 'specimen-x')
            self.assertEqual(dispatch['record_hash'], issued['record_hash'])
            bench.service(2, 4)
            self.assertEqual(old, Instrument(db / 'bench.sqlite').read('reference-4'))
            self.assertEqual(12, bench.probe('new-reference-4', 4)['raw'])
            self.assertEqual(issued, ReleaseDesk(db / 'desk.sqlite').released('X'))

    def test_legacy_tables_are_widened_without_losing_existing_rows(self):
        with tempfile.TemporaryDirectory() as root:
            bench_path = Path(root) / 'bench.sqlite'
            desk_path = Path(root) / 'desk.sqlite'
            with closing(sqlite3.connect(bench_path)) as db, db:
                db.execute('CREATE TABLE dial (id INTEGER PRIMARY KEY, revision INTEGER, gain INTEGER, zero INTEGER)')
                db.execute('INSERT INTO dial VALUES (1,1,1,4)')
                db.execute('CREATE TABLE readings (name TEXT PRIMARY KEY, revision INTEGER, kind TEXT, raw INTEGER)')
                db.execute("INSERT INTO readings VALUES ('old-reference',1,'reference',8)")
            with closing(sqlite3.connect(desk_path)) as db, db:
                db.execute('CREATE TABLE releases (lot TEXT PRIMARY KEY, body TEXT NOT NULL)')
                db.execute("INSERT INTO releases VALUES ('old', '{\"lot\":\"old\"}')")

            bench = Instrument(bench_path)
            # The physical value of a legacy standard cannot be recovered.
            self.assertIsNone(bench.inspect('old-reference')['physical'])
            self.assertEqual({'revision': 1, 'kind': 'reference', 'raw': 8},
                             bench.read('old-reference'))
            desk = ReleaseDesk(desk_path)
            self.assertEqual({'lot': 'old'}, desk.released('old'))
            # A legacy reference is not usable evidence, and a legacy slip has
            # no round binding either.
            with self.assertRaisesRegex(Refused, 'reference_physical_unknown'):
                desk.release(bench, None, 'old-reference', 'old-reference')
            self.assertIsNone(desk.released('X'))


if __name__ == '__main__':
    unittest.main()
