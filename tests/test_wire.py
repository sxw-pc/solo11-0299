import tempfile
import unittest
from pathlib import Path

from subscription_handoff.engine import Refused
from subscription_handoff.receiver import Receiver
from subscription_handoff.wire import Wire, pack, unpack


class WireTests(unittest.TestCase):
    def test_wire_enforces_byte_limit_and_cold_receiver_reads_actual_packet(self):
        dispatch = {'ok': True, 'status': 'dispatched', 'attempt': 'att-1', 'record_hash': 'source-digest',
                    'payload': {'counter': '维护', 'increment': 2}}
        packet = pack('s', 'p', dispatch)
        with tempfile.TemporaryDirectory() as parent:
            wire_path = Path(parent) / 'wire.sqlite'
            receiver_path = Path(parent) / 'receiver.sqlite'
            with self.assertRaises(Refused):
                Wire(wire_path, len(packet) - 1).send('one', packet)
            wire = Wire(wire_path, len(packet))
            ticket = wire.send('one', packet)
            self.assertEqual(ticket, wire.send('one', packet))
            received = unpack(Wire(wire_path, len(packet)).receive('one'))
            Receiver(receiver_path).apply(received['subscription'], received['partition'], received['dispatch'])
            self.assertEqual({'维护': 2}, Receiver(receiver_path).counters())
