import copy
import unittest

from reviewguard.contract import Rejected
from reviewguard.packet import verify
from reviewguard.rules import DEFAULT
from tests.support import World


class CasesTests(unittest.TestCase):
    def setUp(self):
        self.world = World(self)

    def test_cannot_exclude_only_on_text_similarity_even_when_all_flagged(self):
        w = self.world
        w.cluster(True)
        case = w.open(("review-one", "review-two", "review-three"))
        missing = w.decision(case, {"digest": "9"*64})
        before = w.score()
        w.reject("evidence", "judge", "rule-case", missing)
        self.assertEqual(w.score(), before)
        self.assertEqual(w.do("investigator", "case", {"id": case["id"]})["status"], "open")
        self.assertEqual(w.desk.scalar("SELECT COUNT(*) FROM case_rulings"), 0)

    def test_transaction_rolls_back_prior_weight_when_late_item_has_wrong_digest(self):
        w = self.world
        reviews = w.cluster()["items"]
        case = w.open(("review-one", "review-two", "review-three"))
        proof = w.evidence(reviews[0])
        verdict = w.decision(case, proof)
        verdict["decisions"][-1]["evidence"] = "0"*64
        before = w.score()
        w.reject("integrity", "judge", "rule-case", verdict)
        self.assertEqual(w.score(), before)
        self.assertFalse(any(row["disposition"] for row in w.do("seller", "case", {"id": case["id"]})["reviews"]))
        w.do("judge", "rule-case", w.decision(case, proof))
        self.assertEqual(w.score()["counted_reviews"], 2)

    def test_conflicting_proof_requires_independent_resolution(self):
        w = self.world
        review = w.receive()
        case = w.open()
        invalidating = w.evidence(review)
        valid = w.evidence(review, "confirmed", "source-confirmed", "order-feed")
        request = w.decision(case, invalidating)
        w.reject("evidence", "judge", "rule-case", request)
        self.assertEqual(w.score()["weight"], 1)
        scope = {"id": valid["id"], "digest": valid["digest"]}
        w.reject("permissions", "source-check", "withdraw-evidence", scope)
        w.do("order-feed", "withdraw-evidence", scope)
        w.do("judge", "rule-case", request)
        self.assertEqual(w.score()["weight"], 0)
        stored2 = w.do("judge", "rule-case", request)
        self.assertTrue(stored2["replayed"])
        self.assertIsNone(w.score()["rating"])
        self.assertTrue(w.do("auditor", "inspect-evidence", {"shop": "tea"})["valid"])

    def test_new_similar_arrival_invalidates_captured_assessment(self):
        w = self.world
        review = w.receive()
        case = w.open()
        proof = w.evidence(review)
        w.receive("two")
        w.receive("three")
        request = w.decision(case, proof)
        w.reject("stale", "judge", "rule-case", request)
        before = w.do("investigator", "case-comparison", {"id": case["id"]})
        self.assertTrue(before["requires_refresh"])
        w.reject("conflict", "investigator", "refresh-case", {"id": case["id"], "previous": "0"*64})
        snapshot = w.do("investigator", "case", {"id": case["id"]})
        w.do("investigator", "refresh-case", {"id": case["id"], "previous": snapshot["digest"]})
        updated = w.do("investigator", "case", {"id": case["id"]})
        self.assertFalse(w.do("investigator", "case-comparison", {"id": case["id"]})["requires_refresh"])
        w.do("judge", "rule-case", w.decision(updated, proof))
        self.assertEqual(w.score()["counted_reviews"], 2)

    def test_reinstatement_uses_current_purchase_evidence_and_keeps_original_ruling(self):
        w = self.world
        review, case, ruling = w.ruled(True)
        w.publish("prior")
        w.at += 10
        w.do("order-feed", "correct-delivery", {
            "id": "corrected", "delivery": "purchase-one", "state": "revoked", "reason": "新履约记录",
        })
        self.assertEqual(w.do("auditor", "show-review", {"review": review["id"]})["weight"], 0)
        appeal = w.do("review-feed", "submit-appeal", {
            "id": "appeal", "case": case["id"], "review": review["id"], "reason": "来源补充了核验",
        })
        more = {"id": appeal["id"], "original": ruling["digest"], "action": "reinstate", "basis": "独立认定"}
        w.reject("independence", "judge", "decide-appeal", more)
        w.reject("integrity", "appeal-judge", "decide-appeal", {**more, "original": "0"*64})
        w.do("appeal-judge", "decide-appeal", more)
        w.reopen()
        self.assertTrue(w.do("appeal-judge", "decide-appeal", more)["replayed"])
        w.reject("conflict", "appeal-judge", "decide-appeal", {**more, "action": "uphold"})
        self.assertEqual(w.do("auditor", "show-review", {"review": review["id"]})["weight"], 1)
        self.assertEqual(w.do("auditor", "case", {"id": case["id"]})["ruling_digest"], ruling["digest"])
        self.assertEqual(w.do("auditor", "export-score", {"id": "prior"})["publication"]["score"]["counted_reviews"], 2)
        self.assertTrue(w.do("auditor", "inspect-evidence", {"shop": "tea"})["valid"])

    def test_case_exchange_packet_binds_target_history_and_cannot_be_tampered(self):
        w = self.world
        _, case, _ = w.ruled(True)
        released = w.publish("present")
        material = w.do("auditor", "case-packet", {"case": case["id"]})
        proof = {"packet": material["packet"], "expected": material["digest"], "shop": "tea"}
        self.assertEqual(verify(proof)["reviews"], 1)
        self.assertEqual(material["packet"]["publications"][0]["digest"], released["digest"])
        self.assertEqual(material["packet"]["findings"][0]["effect"]["weight"], 0)
        self.assertNotIn("comment", material["packet"]["findings"][0])
        altered = copy.deepcopy(proof)
        altered["packet"]["findings"][0]["effect"]["weight"] = 4
        with self.assertRaises(Rejected):
            verify(altered)
        w.reject("permissions", "seller", "case-packet", {"case": case["id"]})

    def test_appeal_window_uses_the_rule_at_ruling(self):
        w = self.world
        review, case, _ = w.ruled()
        w.at += 1
        w.do("admin", "install-policy", {**DEFAULT, "revision": 2, "appeal_window": 3600})
        w.at += 3600
        item = {"id": "original-window", "case": case["id"], "review": review["id"], "reason": "补充了调查记录"}
        received = w.do("seller", "submit-appeal", item)
        self.assertEqual(received["deadline"], 10000 + DEFAULT["appeal_window"])
        self.assertNotIn("reason", w.do("seller", "appeal", {"id": received["id"]}))
