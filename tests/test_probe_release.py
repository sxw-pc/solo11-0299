"""Operator picks one verification, then releases lots with proven evidence.

The simulated fixture is deliberately gain=1, zero=4 while the release desk
only knows the candidates gain in {1, 2} and zero in {0, 4}.  Every scenario
states the raw readings observed on the bench and checks that a lot is
released only when the consumed reference proves it, and that no round can
inherit another round's calibration.
"""

import unittest
from pathlib import Path

from subscription_handoff.engine import Refused
from subscription_handoff.instrument import GAINS, ZEROS, Instrument
from subscription_handoff.release import ReleaseDesk
from subscription_handoff.wire import Wire, pack, unpack
from tests.test_engine import Scenario


class BenchScenario(Scenario):
    persistent = True

    def setUp(self):
        super().setUp()
        self.root = Path(self.temp.name)
        self.bench = Instrument(self.root / "bench.sqlite", gain=1, zero=4)
        self.desk = ReleaseDesk(self.root / "desk.sqlite")
        self.wire = Wire(self.root / "wire.sqlite", 4096)
        self.dispatched = 0

    def prepare(self):
        self.put("partition", "partition", partition="p")
        self.put("filter", "filter", subscription="s", version=1, any=[{"kind": "maintenance"}])
        self.put("join", "join", subscription="s", member="a")
        self.put("assign", "assign", subscription="s", partition="p", member="a", version=1)

    def order(self, lot, raw, minimum, maximum):
        """Claim the work order with the broker, then place it on the Wire."""
        if not self.dispatched:
            self.prepare()
        self.dispatched += 1
        offset = self.dispatched
        self.put(f"record-{lot}", "publish", partition="p", offset=offset,
                 headers={"kind": "maintenance"},
                 payload={"lot": lot, "raw": raw, "minimum": minimum, "maximum": maximum})
        self.put(f"seal-{lot}", "seal", partition="p", sealed=offset)
        claimed = self.put(f"claim-{lot}", "claim", subscription="s", partition="p",
                           offset=offset, member="a", generation=1)
        self.wire.send(lot, pack("s", "p", claimed))
        return claimed

    def packet(self, lot):
        return self.wire.receive(lot)

    def attempt(self, lot):
        return unpack(self.packet(lot))["dispatch"]["attempt"]

    def sign(self, lot, reference, specimen, **extra):
        return self.desk.release(self.bench, self.packet(lot), reference, specimen, **extra)

    def refusal(self, lot, reference, specimen, **extra):
        with self.assertRaises(Refused) as caught:
            self.sign(lot, reference, specimen, **extra)
        return caught.exception.code

    def sample(self, name, physical):
        return self.bench.measure(name, physical)["raw"]

    def press(self, name, true_value):
        return self.bench.probe(name, true_value)["raw"]

    def specs(self, **lots):
        """Order specifications for rehearsal, keyed by lot name."""
        return [{"lot": lot, "raw": raw, "minimum": low, "maximum": high}
                for lot, (raw, low, high) in lots.items()]


class SocketTests(BenchScenario):
    def test_one_reference_per_round_and_only_compatible_parameters_release(self):
        dispatch = self.order("X", 8, 3, 4)
        # Direct request without a consumed reference must hold the lot.
        self.assertEqual("unknown_reading", self.refusal("X", "reference-4", "specimen-x"))
        self.assertEqual(8, self.sample("specimen-x", 4))
        self.assertIsNone(self.desk.released("X"))

        # Select the true-value-4 standard once: it reads 8, so X is proven.
        self.assertEqual(8, self.press("reference-4", 4))
        evidence = self.bench.inspect("reference-4")
        self.assertEqual({"name": "reference-4", "revision": 1, "kind": "reference",
                          "raw": 8, "physical": 4}, evidence)
        issued = self.sign("X", "reference-4", "specimen-x")
        self.assertEqual([4.0, 4.0], issued["range"])
        # Both candidate settings that explain the measured reference convert
        # X to 4; the slip keeps both rather than inventing one actual dial.
        self.assertEqual([{"gain": 1, "zero": 4}, {"gain": 2, "zero": 0}], issued["parameters"])
        self.assertEqual(dispatch["record_hash"], issued["record_hash"])
        self.assertEqual((1, 8, 8),
                         (issued["round"], issued["reference_reading"], issued["specimen_raw"]))
        self.assertEqual(issued, self.desk.released("X"))

        # The socket is spent; a second reference in this round is refused.
        with self.assertRaisesRegex(Refused, "reference_socket_spent"):
            self.bench.probe("reference-0", 0)

    def test_parameters_incompatible_with_the_reference_never_release(self):
        self.order("X", 8, 3, 4)
        # Repair to gain 2, zero 8: outside the release side's candidates.
        self.bench.service(2, 8)
        self.assertEqual(8, self.sample("specimen-x", 0))
        # The true-value-4 standard now reads 16, which no candidate explains.
        self.assertEqual(16, self.press("reference-4", 4))
        self.assertEqual("no_compatible_parameters", self.refusal("X", "reference-4", "specimen-x"))
        self.assertIsNone(self.desk.released("X"))


class RoundTests(BenchScenario):
    def test_cold_reopen_keeps_the_original_slip_and_round(self):
        self.order("X", 8, 3, 4)
        self.assertEqual(8, self.sample("specimen-x", 4))
        self.assertEqual(8, self.press("reference-4", 4))
        issued = self.sign("X", "reference-4", "specimen-x")
        self.assertEqual((1, 8, 8),
                         (issued["round"], issued["reference_reading"], issued["specimen_raw"]))

        self.bench.service(2, 4)
        self.assertEqual({"revision": 2, "gain": 2, "zero": 4}, self.bench.current())
        self.order("Z", 8, 3, 4)
        self.assertEqual(8, self.sample("specimen-z", 2))

        # Cold reopen: every reading and the slip survive untouched.
        cold_bench = Instrument(self.root / "bench.sqlite")
        cold_desk = ReleaseDesk(self.root / "desk.sqlite")
        self.assertEqual(issued, cold_desk.released("X"))
        self.assertEqual(8, cold_bench.inspect("reference-4")["raw"])
        self.assertEqual(8, cold_bench.inspect("specimen-x")["raw"])

        # Round 1's reference cannot be recycled, nor borrowed across rounds.
        self.assertEqual("reference_not_from_current_round",
                         self.refusal("Z", "reference-4", "specimen-z"))
        self.assertEqual("reference_not_from_current_round",
                         self.refusal("Z", "reference-4", "specimen-x"))
        # Round 2's true-value-4 standard reads 12 and converts Z (raw 8) to 2
        # under the only compatible setting (gain 2, zero 4), so Z stays.
        self.assertEqual(12, self.press("new-reference-4", 4))
        self.assertEqual("lot_out_of_tolerance", self.refusal("Z", "new-reference-4", "specimen-z"))
        self.assertIsNone(self.desk.released("Z"))
        self.assertEqual(issued, self.desk.released("X"))

    def test_new_round_slip_names_the_new_round(self):
        self.order("Z", 8, 2, 4)
        self.bench.service(2, 4)
        self.assertEqual(8, self.sample("specimen-z", 2))
        self.assertEqual(12, self.press("reference-4", 4))
        issued = self.sign("Z", "reference-4", "specimen-z")
        self.assertEqual(2, issued["round"])
        self.assertEqual([2.0, 2.0], issued["range"])
        self.assertEqual([{"gain": 2, "zero": 4}], issued["parameters"])


class DeliverableTests(BenchScenario):
    def plan(self, lot, reference, specs):
        return self.desk.preview(self.bench, self.packet(lot), reference, specs)

    def test_rehearsal_then_release_X_only(self):
        self.order("X", 8, 3, 4)
        self.order("Y", 6, 1, 2)
        self.assertEqual((8, 6), (self.sample("specimen-x", 4), self.sample("specimen-y", 2)))

        # Rehearsal: no socket is spent and neither lot is signed.
        specs = self.specs(X=(8, 3, 4), Y=(6, 1, 2))
        plan = self.plan("X", 4, specs)
        self.assertIsNone(self.bench.current_reference())
        self.assertIsNone(self.desk.released("X"))
        self.assertIsNone(self.desk.released("Y"))
        self.assertIsNone(self.desk.forecasts(self.attempt("X"), 4))
        recall = {item["raw"]: item for item in plan["feedback"]}
        self.assertEqual({4, 8, 12}, set(recall))
        self.assertEqual([], recall[4]["releasable"])
        self.assertEqual(["X"], recall[8]["releasable"])
        self.assertEqual(["Y"], recall[12]["releasable"])
        # The same standard's feedbacks stay apart, each with its own ranges.
        self.assertEqual([4.0, 4.0], recall[8]["lots"][0]["range"])
        self.assertEqual([1.0, 1.0], recall[12]["lots"][1]["range"])

        # Actual press reads 8: X signs while Y stays in store.
        self.assertEqual(8, self.press("reference-4", 4))
        x_slip = self.sign("X", "reference-4", "specimen-x")
        self.assertEqual([4.0, 4.0], x_slip["range"])
        self.assertEqual(x_slip, self.desk.released("X"))
        self.assertEqual("lot_out_of_tolerance", self.refusal("Y", "reference-4", "specimen-y"))
        self.assertIsNone(self.desk.released("Y"))
        # Cold reopen cannot swap in the true-value-0 standard.
        with self.assertRaisesRegex(Refused, "reference_socket_spent"):
            Instrument(self.root / "bench.sqlite").probe("reference-0", 0)

    def test_rehearsal_then_release_Y_only(self):
        self.order("X", 8, 3, 4)
        self.order("Y", 6, 1, 2)
        self.assertEqual((8, 6), (self.sample("specimen-x", 4), self.sample("specimen-y", 2)))
        specs = self.specs(X=(8, 3, 4), Y=(6, 1, 2))
        plan = self.plan("X", 0, specs)
        recall = {item["raw"]: item for item in plan["feedback"]}
        self.assertEqual({0, 4}, set(recall))
        self.assertEqual([], recall[0]["releasable"])
        self.assertEqual(["Y"], recall[4]["releasable"])
        self.assertEqual([1.0, 2.0], recall[4]["lots"][1]["range"])

        self.assertEqual(4, self.press("reference-0", 0))
        y_slip = self.sign("Y", "reference-0", "specimen-y")
        self.assertEqual([1.0, 2.0], y_slip["range"])
        self.assertEqual(4, y_slip["reference_reading"])
        self.assertEqual(y_slip, self.desk.released("Y"))
        self.assertEqual("lot_out_of_tolerance", self.refusal("X", "reference-0", "specimen-x"))
        self.assertIsNone(self.desk.released("X"))
        # Cold reopen cannot press the true-value-4 standard in this round.
        with self.assertRaisesRegex(Refused, "reference_socket_spent"):
            Instrument(self.root / "bench.sqlite").probe("reference-4", 4)

    def test_actual_feedback_must_match_the_forecast_it_was_based_on(self):
        self.order("X", 8, 3, 4)
        self.assertEqual(8, self.sample("specimen-x", 4))
        approval = self.desk.forecast(self.bench, self.packet("X"), 4,
                                      self.specs(X=(8, 3, 4)))
        self.assertEqual(["X"], next(f for f in approval["feedback"] if f["raw"] == 8)["releasable"])
        self.assertEqual(approval, self.desk.forecasts(self.attempt("X"), 4))
        self.assertIsNone(self.bench.current_reference())
        self.assertEqual(8, self.press("reference-4", 4))
        self.assertEqual("forecast_feedback_mismatch",
                         self.refusal("X", "reference-4", "specimen-x", feedback=12))
        issued = self.sign("X", "reference-4", "specimen-x", feedback=8)
        self.assertEqual(8, issued["specimen_raw"])

    def test_same_standard_different_repair_states_become_separate_feedbacks(self):
        # One standard (true value 4) has three plausible feedbacks on the desk.
        # After the repair to gain 2, zero 4 it really reads 12, whose only
        # compatible setting converts both specimens to 2: Y releases, X holds.
        self.order("X", 8, 3, 4)
        self.order("Y", 8, 2, 4)
        self.bench.service(2, 4)
        self.assertEqual(8, self.sample("specimen-x", 2))
        self.assertEqual(8, self.sample("specimen-y", 2))
        specs = self.specs(X=(8, 3, 4), Y=(8, 2, 4))
        recall = {item["raw"]: item for item in self.plan("Y", 4, specs)["feedback"]}
        self.assertEqual({4, 8, 12}, set(recall))
        self.assertEqual(["X", "Y"], recall[8]["releasable"])
        self.assertEqual(["Y"], recall[12]["releasable"])
        self.assertIsNone(self.bench.current_reference())

        self.assertEqual(12, self.press("reference-4", 4))
        y_slip = self.sign("Y", "reference-4", "specimen-y", feedback=12)
        self.assertEqual([2.0, 2.0], y_slip["range"])
        self.assertEqual(12, y_slip["reference_reading"])
        self.assertEqual(2, y_slip["round"])
        self.assertEqual("lot_out_of_tolerance", self.refusal("X", "reference-4", "specimen-x"))
        self.assertIsNone(self.desk.released("X"))


class ScopeTests(BenchScenario):
    def test_readings_are_bound_to_their_round_and_specimen_must_match(self):
        self.order("X", 8, 3, 4)
        self.assertEqual(8, self.sample("specimen-x", 4))
        self.press("reference-4", 4)
        issued = self.sign("X", "reference-4", "specimen-x")
        self.bench.service(2, 4)
        with self.assertRaisesRegex(Refused, "reading_name_used"):
            self.bench.measure("specimen-x", 2)
        # A fresh specimen whose raw reading does not match the order cannot
        # substitute for the released lot's specimen.
        self.assertEqual(4, self.sample("specimen-other", 0))
        self.assertEqual(12, self.press("far-reference", 4))
        self.assertEqual("specimen_reading_mismatch",
                         self.refusal("X", "far-reference", "specimen-other"))
        self.assertEqual(issued, self.desk.released("X"))


class AuditTests(BenchScenario):
    def test_release_and_bench_are_independent_durable_stores(self):
        self.order("X", 8, 3, 4)
        self.assertEqual(8, self.sample("specimen-x", 4))
        self.press("reference-4", 4)
        slip = self.sign("X", "reference-4", "specimen-x")
        self.assertTrue(self.engine.audit()["verified"])
        self.assertEqual(slip, ReleaseDesk(self.root / "desk.sqlite").released("X"))
        self.assertEqual({"name": "reference-4", "revision": 1, "kind": "reference",
                          "raw": 8, "physical": 4},
                         Instrument(self.root / "bench.sqlite").current_reference())
        self.assertEqual(2, len(Instrument(self.root / "bench.sqlite").readings()))


class ParameterCandidateTests(unittest.TestCase):
    def test_candidate_sets_are_the_release_side_boundary(self):
        self.assertEqual((1, 2), GAINS)
        self.assertEqual((0, 4), ZEROS)


if __name__ == "__main__":
    unittest.main()
