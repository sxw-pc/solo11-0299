import tempfile
import unittest
from pathlib import Path

from subscription_handoff.__main__ import open_engine
from subscription_handoff.engine import Refused
from subscription_handoff.splice import SpliceDesk
from subscription_handoff.wire import pack


class SpliceTests(unittest.TestCase):
    def test_cut_replaces_parent_and_sealed_marks_survive_subsequent_cut(self):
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
                   payload={'kit': 'one', 'lengths': [3, 3], 'badge': 2, 'blocked': ['x']})
            submit('source-seal', 'seal', partition='p', sealed=1)
            packet = pack('s', 'p', submit('claim', 'claim', subscription='s', partition='p', offset=1,
                         member='a', generation=1))
            path = Path(folder) / 'rack.sqlite'
            desk = SpliceDesk(path)
            desk.rack.load('sheet', 'abcxabd')
            self.assertEqual({'kerf': 'x', 'left': 'abc', 'right': 'abd'}, desk.rack.cut('sheet', 3, 'left', 'right'))
            with self.assertRaisesRegex(Refused, 'kit_badge_mismatch'):
                desk.seal(packet, 'left', 'right', turn=True)
            proof = desk.seal(packet, 'left', 'right')
            other = SpliceDesk(path)
            other.rack.load('extra', 'abczabz')
            other.rack.cut('extra', 3, 'l-extra', 'r-extra')
            self.assertEqual(proof, other.completed('one'))
            self.assertEqual({'l-extra': 'abc', 'r-extra': 'abz'}, other.rack.pieces())
