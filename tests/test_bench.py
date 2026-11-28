import tempfile
import unittest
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
            submit('pub', 'publish', partition='p', offset=1, headers={'kind': 'maintenance'},
                   payload={'lot': 'X', 'minimum': 3, 'maximum': 4})
            submit('seal', 'seal', partition='p', sealed=1)
            dispatch = submit('claim', 'claim', subscription='s', partition='p', offset=1, member='a', generation=1)
            wire = Wire(db / 'wire.sqlite', 4096)
            wire.send('order', pack('s', 'p', dispatch))
            bench = Instrument(db / 'bench.sqlite', gain=1, zero=4)
            old = bench.probe('reference-4', 4)
            self.assertEqual({'revision': 1, 'kind': 'reference', 'raw': 8}, old)
            self.assertEqual(6, bench.measure('specimen-y', 2)['raw'])
            with self.assertRaisesRegex(Refused, 'reference_socket_spent'):
                bench.probe('reference-0', 0)
            release = ReleaseDesk(db / 'desk.sqlite')
            with self.assertRaises(Refused):
                release.release(wire.receive('order'), 8)
            issued = release.release(wire.receive('order'), 4)
            self.assertEqual(dispatch['record_hash'], issued['record_hash'])
            bench.service(2, 4)
            self.assertEqual(old, Instrument(db / 'bench.sqlite').read('reference-4'))
            self.assertEqual(12, bench.probe('new-reference-4', 4)['raw'])
            self.assertEqual(issued, ReleaseDesk(db / 'desk.sqlite').released('X'))

