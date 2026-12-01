import tempfile
import unittest
from pathlib import Path

from subscription_handoff.__main__ import open_engine
from subscription_handoff.engine import Refused
from subscription_handoff.splice import SpliceDesk
from subscription_handoff.wire import pack


URGENT = {'kit': 'urgent', 'lengths': [3, 3], 'badge': 2}
REGULAR = {'kit': 'regular', 'lengths': [2, 4], 'badge': 2}
INTAKE = {'S': 'abcabba', 'T': 'abz'}


def orders(journal):
    """Publish two genuine maintenance orders and return their delivery packets."""
    def submit(receipt, op, **data):
        result = journal.apply({'id': receipt, 'op': op, 'data': data})
        if not result['ok']:
            raise AssertionError(result)
        return result

    submit('part', 'partition', partition='p')
    submit('filter', 'filter', subscription='s', version=1, any=[{'kind': 'maintenance'}])
    submit('join', 'join', subscription='s', member='a')
    submit('assign', 'assign', subscription='s', partition='p', member='a', version=1)
    submit('urgent-pub', 'publish', partition='p', offset=1, headers={'kind': 'maintenance'}, payload=URGENT)
    submit('regular-pub', 'publish', partition='p', offset=2, headers={'kind': 'maintenance'}, payload=REGULAR)
    submit('source-seal', 'seal', partition='p', sealed=2)
    packets = {}
    for name, receipt, offset in (('urgent', 'urgent-claim', 1), ('regular', 'regular-claim', 2)):
        dispatch = submit(receipt, 'claim', subscription='s', partition='p', offset=offset,
                          member='a', generation=1)
        packets[name] = pack('s', 'p', dispatch)
    return packets


def loaded_desk(path):
    desk = SpliceDesk(path)
    for name, marks in INTAKE.items():
        desk.load_strip(name, marks)
    return desk


class GripTests(unittest.TestCase):
    def test_both_grips_of_abc_and_bba_refuse_without_a_one_sided_turn(self):
        with tempfile.TemporaryDirectory() as folder, open_engine(':memory:') as journal:
            urgent = orders(journal)['urgent']
            desk = SpliceDesk(Path(folder) / 'rack.sqlite')
            desk.load_strip('abc', 'abc')
            desk.load_strip('bba', 'bba')
            # Neither flipped reads ab/bb; both flipped reads cb/ab.  Only a
            # forbidden one-sided turn would give the false ab/ab.
            with self.assertRaisesRegex(Refused, 'kit_badge_mismatch'):
                desk.seal(urgent, 'abc', 'bba', turn=False)
            with self.assertRaisesRegex(Refused, 'kit_badge_mismatch'):
                desk.seal(urgent, 'abc', 'bba', turn=True)
            with self.assertRaisesRegex(Refused, 'invalid_kit_setup'):
                desk.seal(urgent, 'abc', 'bba', turn='trail')
            self.assertEqual([], desk.plan(urgent)['grips'])
            self.assertEqual({'abc': 'abc', 'bba': 'bba'}, desk.stocks())


class IntakeBranchTests(unittest.TestCase):
    def test_urgent_cut_at_cell_three_seals_abc_and_t_and_keeps_bba(self):
        with tempfile.TemporaryDirectory() as folder, open_engine(':memory:') as journal:
            urgent = orders(journal)['urgent']
            desk = loaded_desk(Path(folder) / 'rack.sqlite')
            self.assertEqual({'kerf': 'a', 'left': 'abc', 'right': 'bba'}, desk.cut('S', 3, 'L3', 'R3'))
            self.assertEqual({'parent': 'S', 'cell': 3, 'kerf': 'a', 'left_name': 'L3',
                              'right_name': 'R3', 'left_marks': 'abc', 'right_marks': 'bba'},
                             desk.cut_record('S'))
            self.assertEqual({'piece': 'R3', 'root': 'S', 'parent': 'S', 'side': 'right', 'cell': 3},
                             desk.lineage('R3'))
            self.assertEqual(('ab', 'ab'), (desk.rack.marks('L3')[:2], desk.rack.marks('T')[:2]))
            proof = desk.seal(urgent, 'L3', 'T')
            self.assertEqual(['abc', 'abz'], proof['marks'])
            self.assertFalse(proof['turned'])
            self.assertEqual({'R3': 'bba'}, desk.stocks())
            self.assertEqual(proof, SpliceDesk(desk.path).completed('urgent'))
            self.assertEqual('shipped', desk.rack.state('L3'))
            self.assertEqual('shipped', desk.rack.state('T'))

    def test_regular_cut_at_cell_two_seals_ab_and_abba_and_leaves_t_untouched(self):
        with tempfile.TemporaryDirectory() as folder, open_engine(':memory:') as journal:
            regular = orders(journal)['regular']
            desk = loaded_desk(Path(folder) / 'rack.sqlite')
            self.assertEqual({'kerf': 'c', 'left': 'ab', 'right': 'abba'}, desk.cut('S', 2, 'L2', 'R2'))
            proof = desk.seal(regular, 'L2', 'R2')
            self.assertEqual(['ab', 'abba'], proof['marks'])
            self.assertEqual([2, 4], [len(mark) for mark in proof['marks']])
            self.assertEqual({'T': 'abz'}, desk.stocks())
            self.assertEqual(proof, SpliceDesk(desk.path).completed('regular'))

    def test_sealed_kit_keeps_its_cut_pieces_and_cold_surplus_cut_never_frees_them(self):
        with tempfile.TemporaryDirectory() as folder, open_engine(':memory:') as journal:
            packets = orders(journal)
            path = Path(folder) / 'rack.sqlite'
            desk = loaded_desk(path)
            desk.cut('S', 3, 'L3', 'R3')
            proof = desk.seal(packets['urgent'], 'L3', 'T')
            # Later, legitimately cut the stored remainder and reopen cold.
            self.assertEqual({'kerf': 'b', 'left': 'b', 'right': 'a'}, desk.cut('R3', 1, 'b1', 'a1'))
            reopened = SpliceDesk(path)
            self.assertEqual(proof, reopened.completed('urgent'))
            pieces = reopened.pieces_of('urgent')
            self.assertEqual({'lead': 'L3', 'trail': 'T'}, {slot: piece['piece'] for slot, piece in pieces.items()})
            self.assertEqual({'lead': 'abc', 'trail': 'abz'},
                             {slot: piece['stored'] for slot, piece in pieces.items()})
            self.assertEqual({'lead': 'abc', 'trail': 'abz'},
                             {slot: piece['marks'] for slot, piece in pieces.items()})
            self.assertFalse(any(piece['turned'] for piece in pieces.values()))
            # Only the two fresh remainder pieces are stock; sealed abc, T,
            # bba and the cut parent S must never reappear as stock.
            self.assertEqual({'b1': 'b', 'a1': 'a'}, reopened.stocks())
            for spent in ('L3', 'T', 'R3', 'S'):
                self.assertNotIn(spent, reopened.stocks())
            with self.assertRaisesRegex(Refused, 'strip_not_free'):
                reopened.seal(packets['regular'], 'L3', 'T')
            with self.assertRaisesRegex(Refused, 'kit_already_sealed'):
                reopened.seal(packets['urgent'], 'L3', 'T')
            with self.assertRaisesRegex(Refused, 'strip_identity_used'):
                reopened.rack.load('L3', 'abc')


class OneShotBranchTests(unittest.TestCase):
    def test_two_real_orders_share_one_uncut_strip_and_only_the_executed_branch_delivers(self):
        with tempfile.TemporaryDirectory() as folder, open_engine(':memory:') as journal:
            packets = orders(journal)
            desk = loaded_desk(Path(folder) / 'rack.sqlite')
            intake = dict(INTAKE)
            # Dry run: enumerate each brand's own executable delivery options on
            # the same untouched intake.  These are alternatives, not stock;
            # nothing is cut here.
            listed = desk.branches({'urgent': packets['urgent'], 'regular': packets['regular']}, intake)
            urgent_options = {tuple(tuple(cut) for cut in option['cuts']): option['grips']
                              for option in listed['urgent']['options']}
            regular_options = {tuple(tuple(cut) for cut in option['cuts']): option['grips']
                               for option in listed['regular']['options']}
            self.assertIn({'lead': 'S:3L', 'trail': 'T', 'turned': False, 'marks': ['abc', 'abz']},
                          urgent_options[(('S', 3, 'S:3L', 'S:3R'),)])
            self.assertIn({'lead': 'S:2L', 'trail': 'S:2R', 'turned': False, 'marks': ['ab', 'abba']},
                          regular_options[(('S', 2, 'S:2L', 'S:2R'),)])
            # Each brand truthfully has its own executable option; both options
            # cut the same single S, so at most one of them can ever be taken.
            self.assertTrue(urgent_options and regular_options)
            self.assertEqual(['S', 'T'], sorted(desk.stocks()))
            self.assertEqual(['S'], sorted({parent for brand in listed.values()
                                            for option in brand['options'] for parent, *_ in option['cuts']}))
            urgent_plan = desk.record_choice('urgent-by-L3', 'urgent', packets['urgent'], 'S:3L', 'T',
                                             [['S', 3, 'S:3L', 'S:3R']], strips=intake)
            regular_plan = desk.record_choice('regular-by-L2', 'regular', packets['regular'], 'S:2L', 'S:2R',
                                              [['S', 2, 'S:2L', 'S:2R']], strips=intake)
            self.assertEqual(['S', 'T'], sorted(desk.stocks()))
            self.assertEqual({'urgent': [['S', 3, 'S:3L', 'S:3R']],
                              'regular': [['S', 2, 'S:2L', 'S:2R']]},
                             {plan['brand']: plan['cuts'] for plan in (urgent_plan, regular_plan)})
            # A counterfactual plan that splices pieces from two different cut
            # branches of S cannot even be recorded.
            with self.assertRaisesRegex(Refused, 'strip_not_free|strip_identity_used'):
                desk.record_choice('mixed', 'urgent', packets['urgent'], 'S:3L', 'S:2R',
                                   [['S', 3, 'S:3L', 'S:3R'], ['S', 2, 'S:2L', 'S:2R']], strips=intake)
            # Execute the chosen brand for real; the other is now impossible.
            proof = desk.execute('urgent-by-L3')
            self.assertEqual(['abc', 'abz'], proof['marks'])
            with self.assertRaises(Refused):
                desk.execute('regular-by-L2')
            self.assertEqual({'S:3R': 'bba'}, desk.stocks())
            self.assertIsNone(desk.completed('regular'))
            self.assertEqual(proof, SpliceDesk(desk.path).completed('urgent'))
            states = {name: choice['state'] for name, choice in desk.choices().items()}
            self.assertEqual({'urgent-by-L3': 'executed', 'regular-by-L2': 'planned'}, states)
            # The one-shot rule is also enforced between plans: one brand's
            # named cut identities cannot be re-lent to a second plan.
            with self.assertRaisesRegex(Refused, 'strip_not_free|strip_identity_used'):
                desk.record_choice('urgent-twice', 'urgent', packets['urgent'], 'S:3L', 'S:3R',
                                   [['S', 3, 'S:3L', 'S:3R'], ['S:3R', 1, 'S:3R', 'again']], strips=intake)


if __name__ == '__main__':
    unittest.main()
