import tempfile
import unittest
from pathlib import Path

from subscription_handoff.__main__ import open_engine
from subscription_handoff.engine import Refused
from subscription_handoff.scan_desk import ScanDesk
from subscription_handoff.wire import pack


class OpticalPlateTests(unittest.TestCase):
    def test_same_pattern_can_be_read_at_one_aperture_and_ambiguous_at_another(self):
        with tempfile.TemporaryDirectory() as folder, open_engine(':memory:') as journal:
            def submit(receipt, op, **data):
                result = journal.apply({'id': receipt, 'op': op, 'data': data})
                self.assertTrue(result['ok'], result)
                return result

            submit('part', 'partition', partition='p')
            submit('filter', 'filter', subscription='s', version=1, any=[{'kind': 'maintenance'}])
            submit('join', 'join', subscription='s', member='a')
            submit('assign', 'assign', subscription='s', partition='p', member='a', version=1)
            submit('pub', 'publish', partition='p', offset=1, headers={'kind': 'maintenance'},
                   payload={'pickup': 'old', 'plate': 'R', 'scanners': ['front', 'back']})
            submit('source-seal', 'seal', partition='p', sealed=1)
            packet = pack('s', 'p', submit('claim', 'claim', subscription='s', partition='p', offset=1,
                         member='a', generation=1))
            path = Path(folder) / 'scan.sqlite'
            desk = ScanDesk(path)
            desk.plates.emboss('R', 0b0000)
            desk.plates.emboss('X', 0b0101)
            desk.set_aperture('front', 0b1100)
            desk.set_aperture('back', 0b0011)
            old = desk.collect(packet, 'front', 'R')
            desk.plates.emboss('Y', 0b0110)
            with self.assertRaisesRegex(Refused, 'ambiguous_plate'):
                desk.scan('front', 'X')
            self.assertEqual('X', desk.scan('back', 'X')['plate'])
            desk.set_aperture('front', 0b1000)
            self.assertEqual(old, ScanDesk(path).collected('old'))
