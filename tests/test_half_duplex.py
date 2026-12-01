import tempfile
import unittest
from pathlib import Path

from subscription_handoff.__main__ import open_engine
from subscription_handoff.engine import Refused
from subscription_handoff.receiver import Receiver
from subscription_handoff.wire import HalfDuplex, pack, pack_ack, unpack, unpack_ack


class HalfDuplexTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.receiver_path = root / 'receiver.sqlite'
        self.wire_path = root / 'wire.sqlite'
        self.broker = open_engine(root / 'broker.sqlite')
        self.addCleanup(self.broker.db.close)
        self.submit('part_w', 'partition', partition='west')
        self.submit('part_e', 'partition', partition='east')
        self.submit('filter', 'filter', subscription='s', version=1, any=[{'kind': 'maintenance'}])
        self.submit('join_ana', 'join', subscription='s', member='ana')
        self.submit('join_bo', 'join', subscription='s', member='bo')
        self.submit('assign_w', 'assign', subscription='s', partition='west', member='ana', version=1)
        self.submit('assign_e', 'assign', subscription='s', partition='east', member='ana', version=1)
        self.submit('pub_p', 'publish', partition='west', offset=1,
                    headers={'kind': 'maintenance'}, payload={'counter': 'p', 'increment': 3})
        self.submit('pub_q', 'publish', partition='east', offset=1,
                    headers={'kind': 'maintenance'}, payload={'counter': 'q', 'increment': 5})
        self.submit('seal_w', 'seal', partition='west', sealed=1)
        self.submit('seal_e', 'seal', partition='east', sealed=1)
        self.dispatch_p = self.submit('claim_p', 'claim', subscription='s', partition='west', offset=1,
                                      member='ana', generation=1)
        self.dispatch_q = self.submit('claim_q', 'claim', subscription='s', partition='east', offset=1,
                                      member='ana', generation=1)
        self.packet_q = pack('s', 'east', self.dispatch_q)
        self.ack_p = {'attempt': 'claim_p', 'member': 'ana', 'generation': 1,
                      'hash': self.dispatch_p['record_hash']}

    def submit(self, receipt, op, **data):
        outcome = self.broker.apply({'id': receipt, 'op': op, 'data': data})
        self.assertTrue(outcome['ok'], outcome)
        return outcome

    def new_link(self):
        return HalfDuplex(self.wire_path, tick=4, direction='down', turnaround=1, down_ticks=2, up_ticks=1)

    def deliver(self, arrivals):
        outcomes = {}
        for frame in arrivals:
            if frame['direction'] == 'up':
                ack = unpack_ack(frame['packet'])
                outcomes[frame['name']] = self.broker.apply({'id': frame['name'], 'op': 'ack', 'data': ack})
            else:
                body = unpack(frame['packet'])
                outcomes[frame['name']] = Receiver(self.receiver_path).apply(
                    body['subscription'], body['partition'], body['dispatch'])
        return outcomes

    def attempt_status(self):
        return {row['attempt']: row['status'] for row in self.broker.snapshot()['attempts']}

    def test_neither_business_can_be_promised_on_time_together(self):
        link = self.new_link()
        frames = {'q': {'direction': 'down', 'deadline': 6}, 'p-ack': {'direction': 'up', 'deadline': 7}}
        front = link.plan(frames)
        arrivals = sorted(tuple(sorted(schedule['arrivals'].items())) for schedule in front)
        self.assertEqual([(('p-ack', 6), ('q', 9)), (('p-ack', 8), ('q', 6))], arrivals)
        for schedule in front:
            self.assertFalse(all(schedule['on_time'].values()), schedule)
        self.assertTrue(any(schedule['on_time']['q'] for schedule in front))
        self.assertTrue(any(schedule['on_time']['p-ack'] for schedule in front))
        by_order = {schedule['order'][0]: schedule for schedule in front}
        self.assertEqual([{'kind': 'frame', 'frame': 'q', 'start': 4, 'end': 6},
                          {'kind': 'turnaround', 'start': 6, 'end': 7},
                          {'kind': 'frame', 'frame': 'p-ack', 'start': 7, 'end': 8}],
                         by_order['q']['steps'])
        self.assertEqual([{'kind': 'turnaround', 'start': 4, 'end': 5},
                          {'kind': 'frame', 'frame': 'p-ack', 'start': 5, 'end': 6},
                          {'kind': 'turnaround', 'start': 6, 'end': 7},
                          {'kind': 'frame', 'frame': 'q', 'start': 7, 'end': 9}],
                         by_order['p-ack']['steps'])

    def test_q_first_delivers_q_at_six_and_the_return_receipt_late(self):
        Receiver(self.receiver_path).apply('s', 'west', self.dispatch_p)
        link = self.new_link()
        ticket = link.depart('q', 'down', self.packet_q)
        self.assertEqual({'name': 'q', 'direction': 'down', 'depart': 4, 'duration': 2, 'arrive': 6}, ticket)
        self.assertEqual([], link.advance(5))
        landed = link.advance(6)
        self.assertEqual(['q'], [frame['name'] for frame in landed])
        self.deliver(landed)
        self.assertEqual({'p': 3, 'q': 5}, Receiver(self.receiver_path).counters())
        self.assertEqual({'direction': 'up', 'start': 6, 'end': 7}, link.turnaround())
        self.assertEqual([], link.advance(7))
        self.assertEqual(8, link.depart('p-ack', 'up', pack_ack(self.ack_p))['arrive'])
        outcomes = self.deliver(link.advance(8))
        self.assertTrue(outcomes['p-ack']['ok'], outcomes)
        self.assertGreater(8, 7, 'the return receipt for old p missed its deadline')

    def test_p_first_is_acknowledged_at_six_and_q_arrives_late(self):
        link = self.new_link()
        self.assertEqual({'direction': 'up', 'start': 4, 'end': 5}, link.turnaround())
        self.assertEqual([], link.advance(5))
        self.assertEqual(6, link.depart('p-ack', 'up', pack_ack(self.ack_p))['arrive'])
        outcomes = self.deliver(link.advance(6))
        self.assertTrue(outcomes['p-ack']['ok'], outcomes)
        self.assertEqual('acked', self.attempt_status()['claim_p'])
        self.assertEqual({'direction': 'down', 'start': 6, 'end': 7}, link.turnaround())
        self.assertEqual([], link.advance(7))
        self.assertEqual(9, link.depart('q', 'down', self.packet_q)['arrive'])
        landed = link.advance(9)
        self.assertEqual(['q'], [frame['name'] for frame in landed])
        self.deliver(landed)
        self.assertEqual({'q': 5}, Receiver(self.receiver_path).counters())

    def test_only_direction_and_occupancy_legal_sequences_may_claim_fulfillment(self):
        link = self.new_link()
        with self.assertRaises(Refused) as caught:
            link.depart('p-ack', 'up', pack_ack(self.ack_p))
        self.assertEqual('direction_mismatch', caught.exception.code)
        link.depart('q', 'down', self.packet_q)
        with self.assertRaises(Refused) as caught:
            link.depart('other', 'down', self.packet_q)
        self.assertEqual('link_busy', caught.exception.code)
        with self.assertRaises(Refused) as caught:
            link.depart('p-ack', 'up', pack_ack(self.ack_p))
        self.assertEqual('direction_mismatch', caught.exception.code)
        link.advance(5)
        with self.assertRaises(Refused) as caught:
            link.turnaround()
        self.assertEqual('link_busy', caught.exception.code)
        with self.assertRaises(Refused) as caught:
            link.advance(4)
        self.assertEqual('time_reversal', caught.exception.code)
        link.advance(6)
        self.assertEqual({'direction': 'up', 'start': 6, 'end': 7}, link.turnaround())
        with self.assertRaises(Refused) as caught:
            link.depart('p-ack', 'up', pack_ack(self.ack_p))
        self.assertEqual('link_busy', caught.exception.code)
        link.advance(7)
        self.assertEqual(8, link.depart('p-ack', 'up', pack_ack(self.ack_p))['arrive'])

    def test_extra_legal_occupancy_changes_the_deliverable_schedules(self):
        link = self.new_link()
        frames = {'q': {'direction': 'down', 'deadline': 6}, 'p-ack': {'direction': 'up', 'deadline': 7}}
        before = {tuple(sorted(schedule['arrivals'].items())) for schedule in link.plan(frames)}
        link.depart('maintenance', 'down', self.packet_q)
        link.advance(5)
        after = {tuple(sorted(schedule['arrivals'].items())) for schedule in link.plan(frames)}
        self.assertEqual({(('p-ack', 6), ('q', 9)), (('p-ack', 8), ('q', 6))}, before)
        self.assertEqual({(('p-ack', 8), ('q', 11)), (('p-ack', 10), ('q', 8))}, after)

    def test_reopen_after_takeover_keeps_inflight_q_and_blocks_the_stale_receipt(self):
        Receiver(self.receiver_path).apply('s', 'west', self.dispatch_p)
        link = self.new_link()
        link.depart('q', 'down', self.packet_q)
        self.assertEqual([], link.advance(5))
        link.reconfigure(down_ticks=1)
        self.submit('offer_w', 'offer', subscription='s', partition='west', member='ana', generation=1, to='bo')
        moved = self.submit('take_w', 'take', transfer='offer_w', member='bo')
        self.assertEqual([{'attempt': 'claim_p', 'offset': 1}], moved['requeued'])
        retry = self.submit('claim_p2', 'claim', subscription='s', partition='west', offset=1,
                            member='bo', generation=2)
        self.assertEqual(2, retry['attempt_no'])

        link = HalfDuplex(self.wire_path)
        self.assertEqual({'tick': 5, 'direction': 'down', 'turnaround': 1, 'down_ticks': 1, 'up_ticks': 1},
                         link.state())
        inflight = link.inflight()
        self.assertEqual(1, len(inflight))
        self.assertEqual({'name': 'q', 'direction': 'down', 'depart': 4, 'duration': 2,
                          'arrive': 6, 'status': 'inflight'},
                         {key: value for key, value in inflight[0].items() if key != 'packet'})
        self.assertEqual({'p': 3}, Receiver(self.receiver_path).counters())

        self.assertEqual([], link.advance(5))
        landed = link.advance(6)
        self.assertEqual(['q'], [frame['name'] for frame in landed])
        self.deliver(landed)
        self.assertEqual({'p': 3, 'q': 5}, Receiver(self.receiver_path).counters())

        link.turnaround()
        link.advance(7)
        self.assertEqual(8, link.depart('p-ack', 'up', pack_ack(self.ack_p))['arrive'])
        outcomes = self.deliver(link.advance(8))
        self.assertFalse(outcomes['p-ack']['ok'], outcomes)
        self.assertEqual('stale_partition_owner', outcomes['p-ack']['code'])
        status = self.attempt_status()
        self.assertEqual('requeued', status['claim_p'])
        self.assertEqual('inflight', status['claim_p2'])
        self.assertEqual([], self.broker.snapshot()['acknowledgments'])

        current = {'attempt': 'claim_p2', 'member': 'bo', 'generation': 2, 'hash': retry['record_hash']}
        self.assertEqual(9, link.depart('p-ack-2', 'up', pack_ack(current))['arrive'])
        outcomes = self.deliver(link.advance(9))
        self.assertTrue(outcomes['p-ack-2']['ok'], outcomes)
        self.assertEqual('acked', self.attempt_status()['claim_p2'])

        link.turnaround()
        link.advance(10)
        future = link.depart('q2', 'down', self.packet_q)
        self.assertEqual({'name': 'q2', 'direction': 'down', 'depart': 10, 'duration': 1, 'arrive': 11}, future)


if __name__ == '__main__':
    unittest.main()
