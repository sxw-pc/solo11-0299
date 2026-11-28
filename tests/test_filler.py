import tempfile
import unittest
from pathlib import Path

from subscription_handoff.__main__ import open_engine
from subscription_handoff.engine import Refused
from subscription_handoff.filler import Filler
from subscription_handoff.wire import pack


class FillerTests(unittest.TestCase):
    def test_real_order_and_hose_carryover(self):
        with tempfile.TemporaryDirectory() as folder, open_engine(':memory:') as journal:
            def submit(receipt, op, **data):
                result = journal.apply({'id': receipt, 'op': op, 'data': data})
                self.assertTrue(result['ok'], result)
                return result

            submit('part', 'partition', partition='p')
            submit('f', 'filter', subscription='s', version=1, any=[{'kind': 'maintenance'}])
            submit('j', 'join', subscription='s', member='a')
            submit('a', 'assign', subscription='s', partition='p', member='a', version=1)
            for offset, cup in enumerate(('A', 'B'), start=1):
                submit('pub-'+cup, 'publish', partition='p', offset=offset, headers={'kind': 'maintenance'},
                       payload={'cup': cup, 'units': {cup: 2}})
            submit('seal', 'seal', partition='p', sealed=2)
            packets = {cup: pack('s', 'p', submit('claim-'+cup, 'claim', subscription='s', partition='p',
                       offset=offset, member='a', generation=1)) for offset, cup in enumerate(('A', 'B'), start=1)}
            path = Path(folder) / 'fills.sqlite'
            filler = Filler(path, prime='B')
            filler.stock.receive('A', 2)
            filler.stock.receive('B', 1)
            self.assertEqual('B', filler.push('A', 'B')['deposited'])
            self.assertEqual('A', filler.push('A', 'A')['deposited'])
            self.assertEqual('A', filler.push('B', 'A')['deposited'])
            proof = filler.seal(packets['A'])
            with self.assertRaisesRegex(Refused, 'filler_recipe_mismatch'):
                filler.seal(packets['B'])
            reopened = Filler(path, prime='A')
            reopened.stock.receive('C', 1)
            self.assertEqual('B', reopened.push('C', 'B')['deposited'])
            self.assertEqual({'B': 2}, reopened.seal(packets['B'])['units'])
            self.assertEqual(proof, reopened.seal(packets['A']))
