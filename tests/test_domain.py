from subscription_handoff import history
from subscription_handoff.engine import digest

from tests.test_engine import Scenario, fixture


SUB, WEST, EAST = "alerts", "west", "east"


class HandoffScenario(Scenario):
    def claim(self, receipt, part, offset, who="ana", generation=1):
        return self.put(receipt, "claim", subscription=SUB, partition=part, offset=offset, member=who, generation=generation)

    def acknowledge(self, receipt, attempt, who, generation):
        return self.put(receipt, "ack", attempt=attempt["receipt"], hash=attempt["record_hash"], member=who,
                        generation=generation)

    def initiate(self, receipt, previous, target, *, west=2, east=1, sealed=4):
        return self.put(receipt, "open_migration", subscription=SUB, previous=previous, target=target,
                        scope={WEST: {"generation": west, "sealed": sealed}, EAST: {"generation": east, "sealed": 1}})


class HistoryTests(HandoffScenario):
    def test_dnf_canonicalizes_redundant_conjunctions_and_missing_headers_fail(self):
        self.before("filter1")
        rules = [{"zone": "2", "kind": "safety"}, {"kind": "safety"}, {"zone": "1"}, {"kind": "safety"}]
        chosen = self.put("f", "filter", subscription=SUB, version=1, any=rules)
        second = self.put("g", "filter", subscription=SUB, version=2, any=list(reversed(rules)))
        self.assertEqual(chosen["filter_hash"], second["filter_hash"])
        self.assertEqual(chosen["clauses"], [{"kind": "safety"}, {"zone": "1"}])
        self.assertTrue(history.matches(chosen["clauses"], {"kind": "safety"}))
        self.assertFalse(history.matches(chosen["clauses"], {"kind": "routine"}))
        self.assertFalse(history.matches([], {"kind": "safety"}))
        self.assertTrue(history.matches([{}], {}))

    def test_watermark_is_not_an_assertion_that_every_offset_was_observed(self):
        self.before("join_a")
        observations = list(history.span(self.engine.db, WEST, 4))
        self.assertIsNone(observations[2][1])
        self.assertIsNone(observations[2][2])
        self.put("late_offset", "publish", partition=WEST, offset=3, headers={}, payload=None)
        self.assertEqual(history.record_at(self.engine.db, WEST, 3)["payload"], "null")
        self.refused("immutable_offset", "replace_offset", "publish", partition=WEST, offset=3, headers={}, payload=1)
        self.refused("watermark_not_advancing", "biased", "seal", partition=WEST, sealed=4)

    def test_empty_range_proof_cannot_overlap_event_or_be_rewritten(self):
        self.before("join_a")
        self.refused("gap_over_observed_record", "hide_events", "gap", partition=WEST, lo=2, hi=3, reason="vacant")
        self.put("confirmed", "gap", partition=WEST, lo=3, hi=3, reason="vacant")
        self.refused("overlapping_gap", "reinterpret", "gap", partition=WEST, lo=3, hi=3, reason="opaque")
        self.refused("offset_reserved_by_gap", "late_contradiction", "publish", partition=WEST, offset=3,
                     headers={"kind": "safety"}, payload={"notice": "unexpected"})

    def test_eviction_keeps_digest_and_headers_for_filter_decisions(self):
        items = self.before("join_a")
        check = items["alarm_w"]["record_hash"]
        self.refused("eviction_hash_mismatch", "wrong", "evict", partition=WEST, offset=1, hash="wrong")
        self.put("correct", "evict", partition=WEST, offset=1, hash=check)
        observed = dict(history.record_at(self.engine.db, WEST, 1))
        self.assertIsNone(observed["payload"])
        self.assertEqual(observed["headers"], '{"kind":"safety"}')
        self.assertEqual(observed["hash"], check)


class DeliveryTests(HandoffScenario):
    def test_transfer_requeues_inflight_and_old_ack_cannot_satisfy_cutover(self):
        got = self.before("old_ack")
        self.assertEqual(got["take_w"]["requeued"], [{"attempt": "first_attempt", "offset": 1}])
        self.refused("stale_partition_owner", "late", "ack", attempt="first_attempt", member="ana", generation=1,
                     hash=got["first_attempt"]["record_hash"])
        self.reopen()
        self.initiate("target", 1, 2)
        blocked = self.put("blocked", "checkpoint", job="target")
        self.assertEqual(blocked["spans"][WEST][0]["status"], "awaiting_active_ack")
        next_attempt = self.claim("retry", WEST, 1, "bo", 2)
        self.assertEqual(next_attempt["attempt_no"], 2)
        self.acknowledge("confirmed", next_attempt, "bo", 2)
        repaired = self.put("rescanned", "checkpoint", job="target")
        self.assertEqual(repaired["spans"][WEST][0]["status"], "inherited")

    def test_drain_accepts_already_inflight_ack_but_freezes_dispatch_and_retirement(self):
        got = self.before("take_w")
        self.refused("partition_is_draining", "during_drain", "claim", subscription=SUB, partition=WEST,
                     offset=2, member="ana", generation=1)
        self.refused("member_has_partition_obligation", "retire_target", "retire", subscription=SUB, member="bo")
        self.acknowledge("before_handover", got["first_attempt"], "ana", 1)
        transferred = self.put("transferred", "take", transfer="offer_w", member="bo")
        self.assertEqual(transferred["requeued"], [])
        self.refused("item_already_inflight_or_acked", "unnecessary_retry", "claim", subscription=SUB, partition=WEST,
                     offset=1, member="bo", generation=2)

    def test_cancelled_offer_retains_owner_and_inflight_claims(self):
        got = self.before("take_w")
        self.refused("wrong_transfer_target", "intruder", "take", transfer="offer_w", member="ana")
        result = self.put("withdraw", "cancel_transfer", transfer="offer_w", member="ana", generation=1)
        self.assertEqual(result["generation"], 1)
        self.acknowledge("ack_after_cancel", got["first_attempt"], "ana", 1)
        self.refused("transfer_not_open", "late_take", "take", transfer="offer_w", member="bo")

    def test_ack_binds_specific_attempt_content_and_current_generation(self):
        got = self.before("offer_w")
        first = got["first_attempt"]
        self.refused("ack_hash_mismatch", "wrong_hash", "ack", attempt="first_attempt", member="ana", generation=1,
                     hash=got["alarm_e"]["record_hash"])
        self.assertFalse(self.engine.snapshot()["acknowledgments"])
        self.acknowledge("authentic", first, "ana", 1)
        self.refused("attempt_not_inflight", "repeat_ack", "ack", attempt="first_attempt", member="ana", generation=1,
                     hash=first["record_hash"])

    def test_assignment_never_splits_active_filter_versions(self):
        self.before("assign_e")
        self.refused("assignment_filter_split", "split", "assign", subscription=SUB, partition=EAST, member="ana", version=2)
        self.put("stable", "assign", subscription=SUB, partition=EAST, member="ana", version=1)


class MigrationTests(HandoffScenario):
    def test_expanded_filter_requires_both_replay_ack_and_hole_evidence(self):
        self.before("prove_hole")
        stale_checkpoint = {row["checkpoint"]: row for row in self.engine.snapshot()["checkpoints"]}["check_blocked"]
        self.assertFalse(stale_checkpoint["complete"])
        self.put("vacancy", "gap", partition=WEST, lo=3, hi=3, reason="vacant")
        still = self.put("after_hole", "checkpoint", job="change")
        self.assertEqual(still["status"], "coverage_blocked")
        self.assertEqual([x["status"] for x in still["spans"][WEST]],
                         ["inherited", "awaiting_replay_ack", "vacant", "excluded"])
        self.refused("coverage_incomplete", "cannot_certify", "certify", checkpoint="after_hole")
        attempt = self.put("backfill", "replay_claim", job="change", partition=WEST, offset=2, member="bo", generation=2)
        self.acknowledge("seen", attempt, "bo", 2)
        self.reopen()
        ready = self.put("after_ack", "checkpoint", job="change")
        self.assertEqual(ready["status"], "coverage_complete")
        cert = self.put("cert", "certify", checkpoint="after_ack")
        changed = self.put("promote_ok", "promote", certificate="cert", hash=cert["certificate_hash"])
        self.assertEqual(changed["partitions"], {EAST: {"covered": 1, "generation": 2}, WEST: {"covered": 4, "generation": 3}})
        self.assertTrue(self.engine.audit()["verified"])

    def test_busy_partition_invalidates_certificate_and_replanned_scope_can_promote(self):
        got = self.before("cut_apply")
        original = got["cut_cert"]["certificate_hash"]
        self.put("reverse_offer", "offer", subscription=SUB, partition=WEST, member="bo", generation=2, to="ana")
        self.refused("cutover_partition_draining", "draining", "promote", certificate="cut_cert", hash=original)
        self.put("reverse_take", "take", transfer="reverse_offer", member="ana")
        self.refused("cutover_binding_changed", "generation_changed", "promote", certificate="cut_cert", hash=original)
        self.assertEqual({row["version"] for row in self.engine.snapshot()["assignments"]}, {1})
        self.put("abandon_stale", "cancel_migration", job="change")
        self.reopen()
        self.initiate("refreshed", 1, 2, west=3)
        self.assertEqual(self.put("ready", "checkpoint", job="refreshed")["status"], "coverage_complete")
        certificate = self.put("reissued", "certify", checkpoint="ready")
        promoted = self.put("go", "promote", certificate="reissued", hash=certificate["certificate_hash"])
        self.assertEqual(promoted["partitions"][WEST]["generation"], 4)

    def test_different_hole_types_and_missing_payload_have_different_consequences(self):
        got = self.before("prove_hole")
        self.put("opaque", "gap", partition=WEST, lo=3, hi=3, reason="opaque")
        self.put("evicted", "evict", partition=WEST, offset=2, hash=got["maintenance_w"]["record_hash"])
        checkpoint = self.put("blocked", "checkpoint", job="change")
        self.assertEqual([span["status"] for span in checkpoint["spans"][WEST]],
                         ["inherited", "matching_payload_evicted", "opaque", "excluded"])
        self.refused("record_not_deliverable", "replay_missing", "replay_claim", job="change", partition=WEST,
                     offset=2, member="bo", generation=2)
        self.refused("coverage_incomplete", "cert_blocked", "certify", checkpoint="blocked")

    def test_certificate_covers_ancestral_ack_across_two_filter_revisions(self):
        self.run_events(fixture("demo"))
        self.put("third", "filter", subscription=SUB, version=3, any=[{"kind": "maintenance"}, {"kind": "safety"}])
        self.initiate("follow_up", 2, 3, east=2, west=3)
        checkpoint = self.put("ancestors", "checkpoint", job="follow_up")
        self.assertEqual(checkpoint["status"], "coverage_complete")
        self.assertEqual(checkpoint["spans"][WEST][0], {"lo": 1, "hi": 2, "status": "inherited"})
        self.assertEqual(len(self.engine.snapshot()["acknowledgments"]), 3)

    def test_advancing_watermark_refuses_apply_without_partial_partition_flip(self):
        got = self.before("cut_apply")
        self.put("new_high", "seal", partition=WEST, sealed=5)
        self.refused("cutover_watermark_changed", "stale_cert", "promote", certificate="cut_cert",
                     hash=got["cut_cert"]["certificate_hash"])
        self.assertEqual({row["version"] for row in self.engine.snapshot()["assignments"]}, {1})

    def test_migration_cancel_requeues_candidate_attempt_and_rejects_delayed_ack(self):
        self.before("replay_ack")
        row = history.record_at(self.engine.db, WEST, 2)
        result = self.put("cancel", "cancel_migration", job="change")
        self.assertEqual(result["requeued"], 1)
        self.refused("attempt_not_inflight", "late_ack", "ack", attempt="replay_w2", member="bo", generation=2,
                     hash=row["hash"])
        self.initiate("retry", 1, 2)
        repeated = self.put("repeated", "replay_claim", job="retry", partition=WEST, offset=2, member="bo", generation=2)
        self.assertEqual(repeated["attempt_no"], 2)
        self.acknowledge("next_ack", repeated, "bo", 2)

    def test_active_filter_retains_sole_claim_authority_for_matching_old_items(self):
        self.before("check_blocked")
        self.refused("offset_owned_by_active_filter", "unneeded_replay", "replay_claim", job="change", partition=WEST,
                     offset=1, member="bo", generation=2)
        self.refused("record_excluded_by_filter", "ordinary_claim", "claim", subscription=SUB, partition=WEST, offset=2,
                     member="bo", generation=2)

    def test_certificate_hash_mismatch_preserves_existing_assignments(self):
        got = self.before("cut_apply")
        fingerprint = got["cut_cert"]["certificate_hash"]
        self.refused("certificate_binding_mismatch", "tampered", "promote", certificate="cut_cert", hash=digest(fingerprint))
        self.assertEqual({row["version"] for row in self.engine.snapshot()["assignments"]}, {1})
        self.put("authentic", "promote", certificate="cut_cert", hash=fingerprint)
