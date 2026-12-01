"""Filling orchestration and execution against the physical filler."""

import tempfile
import unittest
from pathlib import Path

from subscription_handoff.__main__ import open_engine
from subscription_handoff.engine import Refused
from subscription_handoff.filler import Filler
from subscription_handoff.wire import pack


class FillingScenario(unittest.TestCase):
    """Build genuine claim packets for maintenance work orders."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="filling-plan-")
        self.addCleanup(self.temp.cleanup)
        self.journal = open_engine(":memory:")
        self.addCleanup(self.journal.db.close)
        self.packet_no = 0

    def submit(self, receipt, op, **data):
        result = self.journal.apply({"id": receipt, "op": op, "data": data})
        self.assertTrue(result["ok"], result)
        return result

    def open_orders(self, recipes):
        """Publish recipes, seal the partition and claim one packet per cup."""
        self.packet_no += 1
        tag = str(self.packet_no)
        self.submit("part-" + tag, "partition", partition="p" + tag)
        self.submit("filter-" + tag, "filter", subscription="s" + tag, version=1,
                    any=[{"kind": "maintenance"}])
        self.submit("join-" + tag, "join", subscription="s" + tag, member="m")
        self.submit("assign-" + tag, "assign", subscription="s" + tag, partition="p" + tag,
                    member="m", version=1)
        packets = {}
        for offset, (cup, units) in enumerate(recipes.items(), start=1):
            self.submit(f"pub-{tag}-{cup}", "publish", partition="p" + tag, offset=offset,
                        headers={"kind": "maintenance"}, payload={"cup": cup, "units": units})
        self.submit("seal-" + tag, "seal", partition="p" + tag, sealed=len(recipes))
        for offset, cup in enumerate(recipes, start=1):
            dispatch = self.submit(f"claim-{tag}-{cup}", "claim", subscription="s" + tag,
                                   partition="p" + tag, offset=offset, member="m", generation=1)
            packets[cup] = pack("s" + tag, "p" + tag, dispatch)
        return packets

    def filler(self, prime="B", stock=None):
        path = Path(self.temp.name) / f"fill-{self.packet_no}.sqlite"
        filler = Filler(path, prime=prime)
        for material, count in (stock or {}).items():
            filler.stock.receive(material, count)
        return filler

    def reopened(self, filler, prime="A"):
        return Filler(filler.path, prime=prime)

    def summary(self, plan):
        return [(action["op"], action.get("material"), action["cup"]) for action in plan["actions"]]


class CarryoverTests(FillingScenario):
    def test_one_push_moves_hose_charge_and_keeps_new_charge(self):
        filler = self.filler(stock={"A": 2, "B": 1})
        self.assertEqual("B", filler.hose())
        pushed = filler.push("A", "B")
        self.assertEqual({"cup": "B", "deposited": "B", "hose": "A"}, pushed)
        # The cup really holds one B; the hose holds one A and it is not shipped.
        self.assertEqual({"B": 1}, filler.contents("B"))
        self.assertEqual("A", filler.hose())
        self.assertEqual({"A": 1, "B": 1}, filler.stock.contents())
        self.assertEqual({}, filler.seals())

    def test_planner_never_claims_the_hose_charge_as_delivered(self):
        # A single A is not enough to deposit two A units, so nothing is sealable.
        packets = self.open_orders({"A": {"A": 2}})
        filler = self.filler(stock={"A": 1, "B": 1})
        plan = filler.plan(packets)
        self.assertEqual([], plan["actions"])
        self.assertEqual([], plan["sealed"])
        self.assertIn("A", plan["unfulfilled"])


class TwoCupChoiceTests(FillingScenario):
    RECIPES = {"A": {"A": 2}, "B": {"B": 2}}

    def test_a_first_then_b_first_are_both_legal_maxima(self):
        packets = self.open_orders(self.RECIPES)
        filler = self.filler(stock={"A": 2, "B": 1})
        shown = filler.reachable_sets(packets)
        # With only three physical deliveries at most one pure cup can fill.
        self.assertIn(frozenset({"A"}), shown)
        self.assertIn(frozenset({"B"}), shown)
        self.assertNotIn(frozenset({"A", "B"}), shown)

        kept_a = filler.plan(packets, prefer="A")
        self.assertEqual([("push", "A", "B"), ("push", "A", "A"), ("push", "B", "A"),
                         ("seal", None, "A")], self.summary(kept_a))
        # B receives one B along the way, but only one; it cannot be sealed.
        self.assertEqual({"B": {"B": 1}, "A": {"A": 2}}, kept_a["units"])
        self.assertEqual(["B"], kept_a["unfulfilled"])

        kept_b = filler.plan(packets, prefer="B")
        # B is sealed first; A receives one genuine A but can never reach two.
        self.assertEqual([("push", "A", "B"), ("push", "B", "A"), ("push", "A", "B"),
                         ("seal", None, "B")], self.summary(kept_b))
        self.assertEqual({"B": {"B": 2}, "A": {"A": 1}}, kept_b["units"])
        self.assertEqual(["A"], kept_b["unfulfilled"])

    def test_a_priority_executes_with_one_b_stranded(self):
        packets = self.open_orders(self.RECIPES)
        filler = self.filler(stock={"A": 2, "B": 1})
        result = filler.execute(filler.plan(packets, prefer="A"))
        self.assertEqual({"A": 2}, result["sealed"]["A"]["units"])
        self.assertNotIn("B", result["sealed"])
        self.assertEqual({"A": {"A": 2}, "B": {"B": 1}}, result["units"])
        self.assertEqual("B", result["hose"])
        self.assertEqual({}, result["stock"])

    def test_b_priority_executes_and_leaves_a_unsatisfied(self):
        packets = self.open_orders(self.RECIPES)
        filler = self.filler(stock={"A": 2, "B": 1})
        result = filler.execute(filler.plan(packets, prefer="B"))
        self.assertEqual({"B": 2}, result["sealed"]["B"]["units"])
        self.assertNotIn("A", result["sealed"])
        self.assertEqual({"A": {"A": 1}, "B": {"B": 2}}, result["units"])
        self.assertEqual("A", result["hose"])
        self.assertEqual({}, result["stock"])


class ReflowTests(FillingScenario):
    RECIPES = {"A": {"A": 2}, "B": {"B": 2}}

    def _seal_a_and_strand_one_b(self):
        packets = self.open_orders(self.RECIPES)
        filler = self.filler(prime="B", stock={"A": 2, "B": 1})
        self.assertEqual("B", filler.push("A", "B")["deposited"])
        self.assertEqual("A", filler.push("A", "A")["deposited"])
        self.assertEqual("A", filler.push("B", "A")["deposited"])
        proof = filler.seal(packets["A"])
        self.assertEqual({"A": 2}, proof["units"])
        self.assertEqual({"B": 1}, filler.contents("B"))
        self.assertEqual("B", filler.hose())
        with self.assertRaisesRegex(Refused, "filler_recipe_mismatch"):
            filler.seal(packets["B"])
        return packets, filler, proof

    def test_new_c_tops_out_the_stranded_b_without_touching_the_a_seal(self):
        packets, filler, proof = self._seal_a_and_strand_one_b()
        filler.stock.receive("C", 1)
        cold = self.reopened(filler, prime="A")
        # Cold open must not invent a new hose charge: the stored B is still there.
        self.assertEqual("B", cold.hose())
        self.assertEqual({"B": 1}, cold.contents("B"))
        plan = cold.plan(packets, prefer="B")
        self.assertEqual([("push", "C", "B"), ("seal", None, "B")], self.summary(plan))
        result = cold.execute(plan)
        self.assertEqual({"B": 2}, result["sealed"]["B"]["units"])
        self.assertEqual(proof, result["sealed"]["A"])
        self.assertEqual("C", result["hose"])
        self.assertEqual({}, result["stock"])
        self.assertEqual({"A": {"A": 2}, "B": {"B": 2}}, result["units"])

    def test_sealed_a_is_never_reformulated_even_with_new_stock(self):
        packets, filler, proof = self._seal_a_and_strand_one_b()
        filler.stock.receive("A", 2)
        cold = self.reopened(filler, prime="A")
        plan = cold.plan(packets)
        # A is already delivered; only B is pending, so no A push is planned.
        self.assertNotIn(("push", "A", "A"), self.summary(plan))
        self.assertEqual({"A", "B"}, set(plan["sealed"]))
        self.assertEqual(proof, cold.seal(packets["A"]))
        self.assertEqual(proof, cold.seal_record("A"))

    def test_can_seal_both_after_the_second_stage_limit(self):
        packets, filler, proof = self._seal_a_and_strand_one_b()
        filler.stock.receive("C", 1)
        cold = self.reopened(filler, prime="A")
        shown = cold.reachable_sets(packets)
        self.assertEqual(
            [frozenset({"A"}), frozenset({"A", "B"})], shown)
        result = cold.execute(cold.plan(packets, prefer="B"))
        self.assertEqual({"A": 2}, result["sealed"]["A"]["units"])
        self.assertEqual(proof, result["sealed"]["A"])
        self.assertEqual({"B": 2}, result["sealed"]["B"]["units"])


class MaximalityTests(FillingScenario):
    def test_a_larger_reachable_delivery_is_never_left_out(self):
        # A×2 + B×2 on the shelf reaches both pure cups within six pushes.
        packets = self.open_orders({"A": {"A": 2}, "B": {"B": 2}})
        filler = self.filler(prime="B", stock={"A": 2, "B": 2})
        shown = filler.reachable_sets(packets)
        self.assertIn(frozenset({"A", "B"}), shown)
        plan = filler.plan(packets, prefer="A")
        self.assertEqual(frozenset({"A", "B"}), frozenset(plan["sealed"]))
        result = filler.execute(plan)
        self.assertEqual({"A": 2}, result["sealed"]["A"]["units"])
        self.assertEqual({"B": 2}, result["sealed"]["B"]["units"])
        self.assertEqual(plan["hose"], result["hose"])
        self.assertEqual({}, result["stock"])

    def test_orders_are_bounded_to_two_cups_three_materials(self):
        packets = self.open_orders({"A": {"A": 2, "B": 1}, "B": {"C": 1}})
        filler = self.filler(prime="C", stock={"A": 2, "B": 1, "C": 1})
        # Three materials across two cups are allowed.
        plan = filler.plan(packets)
        self.assertIsInstance(plan["actions"], list)
        overflow = self.open_orders({"A": {"A": 1}, "B": {"B": 1}, "C": {"C": 1}})
        with self.assertRaisesRegex(Refused, "filler_too_many_cups"):
            filler.plan(overflow)

    def test_execution_refuses_a_stale_plan_without_moving_stock(self):
        packets = self.open_orders({"A": {"A": 2}})
        filler = self.filler(stock={"A": 2, "B": 1})
        plan = filler.plan(packets)
        filler.push("A", "B")  # physical change after planning
        self.assertEqual({"A": 1, "B": 1}, filler.stock.contents())
        with self.assertRaisesRegex(Refused, "filler_plan_stale"):
            filler.execute(plan)
        # The refused execution did not push or withdraw anything else.
        self.assertEqual({"A": 1, "B": 1}, filler.stock.contents())
        self.assertEqual({"B": 1}, filler.contents("B"))

    def test_sealed_cup_cannot_be_reopened_or_reformulated(self):
        packets = self.open_orders({"X": {"A": 2}})
        filler = self.filler(prime="A", stock={"A": 2})
        result = filler.orchestrate(packets, prefer="X")
        self.assertEqual({"A": 2}, result["sealed"]["X"]["units"])
        with self.assertRaisesRegex(Refused, "filler_cup_sealed"):
            filler.push("A", "X")

    def test_planner_is_read_only_and_orders_are_bounded(self):
        packets = self.open_orders({"A": {"A": 2}, "B": {"B": 2}})
        filler = self.filler(stock={"A": 2, "B": 1})
        before = filler.snapshot()
        filler.plan(packets)
        self.assertEqual(before, filler.snapshot())
        with self.assertRaisesRegex(Refused, "filler_invalid_push_limit"):
            filler.plan(packets, max_pushes=7)


if __name__ == "__main__":
    unittest.main()
