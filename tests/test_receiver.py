import tempfile
import unittest
from pathlib import Path

from subscription_handoff.__main__ import open_engine
from subscription_handoff.engine import Refused
from subscription_handoff.receiver import Receiver


class ReceiverTests(unittest.TestCase):
    def test_claim_is_materialized_in_an_independent_store(self):
        with tempfile.TemporaryDirectory() as root:
            receiver_path = Path(root) / 'receiver.sqlite'
            with open_engine(':memory:') as journal:
                def submit(receipt, op, **data):
                    outcome = journal.apply({'id': receipt, 'op': op, 'data': data})
                    self.assertTrue(outcome['ok'], outcome)
                    return outcome

                submit('part', 'partition', partition='p')
                submit('filter', 'filter', subscription='s', version=1, any=[{'kind': 'maintenance'}])
                submit('join', 'join', subscription='s', member='a')
                submit('assign', 'assign', subscription='s', partition='p', member='a', version=1)
                submit('record', 'publish', partition='p', offset=1,
                       headers={'kind': 'maintenance'}, payload={'counter': 'serviced', 'increment': 2})
                submit('seal', 'seal', partition='p', sealed=1)
                dispatch = submit('claim', 'claim', subscription='s', partition='p', offset=1, member='a', generation=1)
                first = Receiver(receiver_path).apply('s', 'p', dispatch)
                self.assertEqual(first, Receiver(receiver_path).apply('s', 'p', dispatch))
                self.assertEqual({'serviced': 2}, Receiver(receiver_path).counters())
                with self.assertRaises(Refused):
                    Receiver(receiver_path).apply('s', 'p', {**dispatch, 'payload': {'counter': 'serviced', 'increment': 5}})
                submit('ack', 'ack', attempt='claim', member='a', generation=1, hash=first['record_hash'])
