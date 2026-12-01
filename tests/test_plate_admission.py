import tempfile
import unittest
from pathlib import Path

from subscription_handoff.__main__ import open_engine
from subscription_handoff.engine import Refused
from subscription_handoff.scan_desk import ScanDesk
from subscription_handoff.wire import pack

LEFT = 0b1100
RIGHT = 0b0011


class PlateAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.journal = open_engine(':memory:')
        self.addCleanup(self.journal.db.close)
        self.path = Path(self.temp.name) / 'desk.sqlite'
        self.desk = ScanDesk(self.path)
        self.desk.plates.emboss('R', 0b0000)
        self.desk.set_aperture('left', LEFT)
        self.desk.set_aperture('right', RIGHT)
        self.offset = 0

    def submit(self, receipt, op, **data):
        result = self.journal.apply({'id': receipt, 'op': op, 'data': data})
        self.assertTrue(result['ok'], result)
        return result

    def order(self, plate, pickup, scanners):
        """Publish one real work order and pack its dispatch for the wire."""
        self.offset += 1
        if self.offset == 1:
            self.submit('part', 'partition', partition='p')
            self.submit('filter', 'filter', subscription='s', version=1, any=[{'kind': 'maintenance'}])
            self.submit('join', 'join', subscription='s', member='a')
            self.submit('assign', 'assign', subscription='s', partition='p', member='a', version=1)
        self.submit(f'pub-{pickup}', 'publish', partition='p', offset=self.offset,
                    headers={'kind': 'maintenance'},
                    payload={'pickup': pickup, 'plate': plate, 'scanners': scanners})
        self.submit(f'seal-{pickup}', 'seal', partition='p', sealed=self.offset)
        dispatch = self.submit(f'claim-{pickup}', 'claim', subscription='s', partition='p',
                               offset=self.offset, member='a', generation=1)
        return pack('s', 'p', dispatch)

    def assert_receipt(self, receipt, scanner, mask, signal, plate):
        self.assertEqual(scanner, receipt['scanner'])
        self.assertEqual(mask, receipt['mask'])
        self.assertEqual(signal, receipt['signal'])
        self.assertEqual(plate, receipt['plate'])

    def assert_collision(self, error, head, plates, mask, signal):
        self.assertEqual('plate_collision', error.code)
        self.assertEqual(head, error.details['head'])
        self.assertEqual(plates, error.details['plates'])
        self.assertEqual(mask, error.details['mask'])
        self.assertEqual(signal, error.details['signal'])

    def test_existing_pair_collides_at_left_but_reads_apart_at_right(self):
        self.desk.plates.emboss('X', 0b0101)
        self.desk.plates.emboss('Y', 0b0110)
        # An embossed code is permanent and cannot be redone.
        with self.assertRaisesRegex(Refused, 'plate_permanent'):
            self.desk.plates.emboss('X', 0b1111)
        # The full codes differ, yet the left window projects both to 0100.
        self.assertNotEqual(self.desk.plates.project('X', 0b1111), self.desk.plates.project('Y', 0b1111))
        self.assertEqual(0b0100, self.desk.plates.project('X', LEFT))
        self.assertEqual(0b0100, self.desk.plates.project('Y', LEFT))
        with self.assertRaisesRegex(Refused, 'ambiguous_plate'):
            self.desk.scan('left', 'X')
        with self.assertRaisesRegex(Refused, 'ambiguous_plate'):
            self.desk.scan('left', 'Y')
        self.assertEqual('X', self.desk.scan('right', 'X')['plate'])
        self.assertEqual('Y', self.desk.scan('right', 'Y')['plate'])

    def test_retuned_head_keeps_old_receipt_and_refuses_new_colliding_pickup(self):
        first_packet = self.order('X', 'x-first', ['left', 'right'])
        delivered = self.desk.deliver({'X': 0b0101}, [(first_packet, 'left')])
        self.assertEqual({'X': 0b0101}, delivered['embossed'])
        (first,) = delivered['receipts']
        self.assert_receipt(first, 'left', LEFT, 0b0100, 'X')
        self.assertEqual('x-first', first['pickup'])

        # The maintenance crew legally retunes the left head; the pickup store reopens.
        self.desk.set_aperture('left', 0b1010)
        self.desk = ScanDesk(self.path)

        second_packet = self.order('X', 'x-second', ['left', 'right'])
        # At the new aperture both X and the old plate R read as 0000.
        self.assertEqual(0, self.desk.plates.project('X', 0b1010))
        self.assertEqual(0, self.desk.plates.project('R', 0b1010))
        with self.assertRaisesRegex(Refused, 'ambiguous_plate'):
            self.desk.scan('left', 'R')
        with self.assertRaisesRegex(Refused, 'ambiguous_plate'):
            self.desk.collect(second_packet, 'left', 'X')
        self.assertIsNone(self.desk.collected('x-second'))

        # The same unfinished order still holds a valid right-head authorization.
        second = self.desk.collect(second_packet, 'right', 'X')
        self.assert_receipt(second, 'right', RIGHT, 0b0001, 'X')
        self.assertEqual('x-second', second['pickup'])

        # The first left receipt still shows the original aperture and observation.
        self.assertEqual(first, self.desk.collected('x-first'))
        self.assertEqual(LEFT, self.desk.collected('x-first')['mask'])
        self.assertEqual(0b0100, self.desk.collected('x-first')['signal'])
        self.assertEqual('x-first', self.desk.collected('x-first')['pickup'])

    def test_urgent_x_is_embossed_and_collected_at_both_heads(self):
        batch = self.desk.plan({'X': [0b0101, 0b1010]})
        self.assertEqual({'X': 0b0101}, batch)
        delivered = self.desk.deliver(batch, [(self.order('X', 'x-left', ['left']), 'left'),
                                              (self.order('X', 'x-right', ['right']), 'right')])
        self.assertEqual({'X': 0b0101}, delivered['embossed'])
        # Y and Z were never embossed.
        self.assertEqual({'R': 0b0000, 'X': 0b0101}, self.desk.plates.inventory())
        receipts = {receipt['pickup']: receipt for receipt in delivered['receipts']}
        self.assertEqual(['x-left', 'x-right'], sorted(receipts))
        self.assert_receipt(receipts['x-left'], 'left', LEFT, 0b0100, 'X')
        self.assert_receipt(receipts['x-right'], 'right', RIGHT, 0b0001, 'X')

    def test_routine_yz_batch_is_embossed_and_collected_at_both_heads(self):
        batch = self.desk.plan({'Y': [0b0110], 'Z': [0b1001]})
        self.assertEqual({'Y': 0b0110, 'Z': 0b1001}, batch)
        delivered = self.desk.deliver(batch, [(self.order('Y', 'y-left', ['left']), 'left'),
                                              (self.order('Y', 'y-right', ['right']), 'right'),
                                              (self.order('Z', 'z-left', ['left']), 'left'),
                                              (self.order('Z', 'z-right', ['right']), 'right')])
        # X was never embossed.
        self.assertEqual({'R': 0b0000, 'Y': 0b0110, 'Z': 0b1001}, self.desk.plates.inventory())
        receipts = {receipt['pickup']: receipt for receipt in delivered['receipts']}
        self.assertEqual(['y-left', 'y-right', 'z-left', 'z-right'], sorted(receipts))
        self.assert_receipt(receipts['y-left'], 'left', LEFT, 0b0100, 'Y')
        self.assert_receipt(receipts['y-right'], 'right', RIGHT, 0b0010, 'Y')
        self.assert_receipt(receipts['z-left'], 'left', LEFT, 0b1000, 'Z')
        self.assert_receipt(receipts['z-right'], 'right', RIGHT, 0b0001, 'Z')

    def test_one_more_plate_reports_colliding_head_and_plate_pair(self):
        # Each candidate encoding is deliverable on its own next to R.
        self.assertEqual({'X': 0b0101}, self.desk.plan({'X': [0b0101, 0b1010]}))
        self.assertEqual({'Y': 0b0110}, self.desk.plan({'Y': [0b0110]}))
        self.assertEqual({'Z': 0b1001}, self.desk.plan({'Z': [0b1001]}))
        # No encoding of X can join Y or Z in one collision-free delivery set.
        with self.assertRaises(Refused) as caught:
            self.desk.plan({'X': [0b0101, 0b1010], 'Y': [0b0110]})
        self.assert_collision(caught.exception, 'left', ['X', 'Y'], LEFT, 0b0100)
        with self.assertRaises(Refused) as caught:
            self.desk.plan({'X': [0b0101, 0b1010], 'Z': [0b1001]})
        self.assert_collision(caught.exception, 'right', ['X', 'Z'], RIGHT, 0b0001)
        with self.assertRaises(Refused) as caught:
            self.desk.plan({'X': [0b0101, 0b1010], 'Y': [0b0110], 'Z': [0b1001]})
        self.assert_collision(caught.exception, 'left', ['X', 'Y'], LEFT, 0b0100)
        # The rehearsal left no entities behind.
        self.assertEqual({'R': 0b0000}, self.desk.plates.inventory())

    def test_delivery_is_capped_at_four_plates_and_two_heads(self):
        with self.assertRaises(Refused) as caught:
            self.desk.plan({'X': [0b0101], 'Y': [0b0110], 'Z': [0b1001], 'W': [0b1111]})
        self.assertEqual('plate_limit_exceeded', caught.exception.code)
        with self.assertRaises(Refused) as caught:
            self.desk.plan({'R': [0b0000]})
        self.assertEqual('plate_permanent', caught.exception.code)
        self.desk.set_aperture('spare', 0b1010)
        with self.assertRaises(Refused) as caught:
            self.desk.plan({'X': [0b0101]})
        self.assertEqual('head_limit_exceeded', caught.exception.code)
        self.assertEqual({'R': 0b0000}, self.desk.plates.inventory())


if __name__ == '__main__':
    unittest.main()
