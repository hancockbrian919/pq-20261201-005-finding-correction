import json
import tempfile
import unittest
from pathlib import Path

from reviewguard.contract import Rejected, read
from reviewguard.feeds import make_key, seal
from tests.support import World


class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.world = World(self)

    def test_purchase_binding_fails_closed_across_customer_shop_and_service(self):
        w = self.world
        item = w.review(verified=True)
        for key, value in (("shop", "bread"), ("customer", "alternate"), ("service", "other")):
            with self.subTest(key=key):
                w.reject("purchase", "review-feed", "receive-review", {**item, key: value})
        self.assertEqual(w.desk.scalar("SELECT COUNT(*) FROM reviews"), 0)
        first = w.do("review-feed", "receive-review", item)
        self.assertEqual(first["weight"], 4)
        self.assertTrue(w.do("review-feed", "receive-review", item)["replayed"])
        w.reject("duplicate", "review-feed", "receive-review", {**item, "id": "second-id"})
        w.reject("conflict", "review-feed", "receive-review", {**item, "stars": 5})
        self.assertEqual(w.score()["counted_reviews"], 1)

    def test_invalid_last_batch_item_leaves_no_effects_or_partial_scans(self):
        w = self.world
        valid = w.review("a")
        invalid = w.review("z", delivery="unknown")
        before = w.desk.scalar("SELECT COUNT(*) FROM journal")
        request = {"id": "two", "reviews": [valid, invalid]}
        w.reject("purchase", "review-feed", "receive-batch", request)
        for table in ("reviews", "assessments", "effects", "score_events", "batches"):
            self.assertEqual(w.desk.scalar(f"SELECT COUNT(*) FROM {table}"), 0)
        self.assertEqual(w.desk.scalar("SELECT COUNT(*) FROM journal"), before)
        request["reviews"][1].pop("delivery")
        actual = w.do("review-feed", "receive-batch", request)
        self.assertEqual([item["id"] for item in actual["items"]], ["review-a", "review-z"])
        request["reviews"].reverse()
        self.assertTrue(w.do("review-feed", "receive-batch", request)["replayed"])
        self.assertEqual(w.score()["counted_reviews"], 2)

    def test_similar_verified_comments_are_hints_regardless_of_stars(self):
        w = self.world
        w.cluster(True)
        queue = w.do("investigator", "review-queue", {"shop": "tea", "state": "unreviewed", "limit": 1})
        self.assertEqual(queue["items"][0]["signals"], ["similar-evidence"])
        self.assertEqual(queue["items"][0]["purchase"], "verified")
        w.open()
        self.assertEqual(w.score()["counted_reviews"], 3)
        self.assertEqual(w.score()["rating"], "3.00")
        later = w.do("investigator", "review-queue", {"shop": "tea", "after": queue["next"]})
        self.assertTrue(later["items"])
        seller = w.do("seller", "case", {"id": "first-case"})
        self.assertNotIn("evidence", seller)
        self.assertNotIn("purpose", seller)
        w.reject("permissions", "seller", "assessment-history", {"review": "review-one"})

    def test_exact_purchase_window_and_late_evidence_are_distinguished(self):
        w = self.world
        facts = w.delivery(completed=5)
        w.at = 604_805
        w.do("order-feed", "register-delivery", facts)
        review = w.review(delivery=facts["id"])
        w.reject("purchase", "review-feed", "receive-review", review)
        review["observed"] -= 1
        attached = w.do("review-feed", "receive-review", review)
        self.assertEqual(attached["weight"], 4)
        w.at += 1
        update = {"id": "withdraw", "delivery": facts["id"], "state": "revoked", "reason": "独立履约更正"}
        w.do("order-feed", "correct-delivery", update)
        self.assertEqual(w.score()["weight"], 1)
        self.assertTrue(w.do("order-feed", "correct-delivery", update)["replayed"])
        history = w.do("auditor", "delivery-history", {"delivery": facts["id"]})
        self.assertEqual(history["review"], attached["id"])
        self.assertEqual([row["id"] for row in history["corrections"]], ["withdraw"])

    def test_distinct_receipt_time_is_used_when_old_evaluation_comes_late(self):
        w = self.world
        old = w.review("old", observed=9000)
        w.receive("new", verified=True)
        w.at += 900
        arrived = w.do("review-feed", "receive-review", old)
        result = w.do("auditor", "show-review", {"review": arrived["id"]})
        self.assertEqual(result["observed"], 9000)
        self.assertEqual(result["recorded"], 10_900)
        w.reject("format", "review-feed", "receive-review", {**old, "id": "future", "observed": 10_901})

    def test_signed_import_key_rotation_and_replay_preserve_scope(self):
        w = self.world
        created = make_key(w.root, {"stream": "comments", "edition": 1})
        w.do("admin", "register-stream", {
            "id": "comments", "owner": "review-feed", "kind": "review", "shop": "tea",
            "commitment": created["commitment"],
        })
        first = {"stream": "comments", "edition": 1, "sequence": 1, "previous": None,
                 "occasion": w.at, "items": [w.review("first")]}
        sealed = seal(w.root, first)
        wrong = {**sealed, "auth": "0"*64}
        w.reject("integrity", "review-feed", "receive-source", wrong)
        received = w.do("review-feed", "receive-source", sealed)
        self.assertEqual(received["sequence"], 1)
        self.assertEqual(w.score()["weight"], 1)
        w.at += 2
        newer = make_key(w.root, {"stream": "comments", "edition": 2})
        w.do("admin", "rotate-stream", {"id": "comments", "edition": 2, "sequence_from": 2,
                                       "commitment": newer["commitment"]})
        self.assertTrue(w.do("review-feed", "receive-source", sealed)["replayed"])
        modified = {"stream": "comments", "edition": 1, "sequence": 2, "previous": received["digest"],
                    "occasion": w.at, "items": [w.review("next")]}
        w.reject("integrity", "review-feed", "receive-source", seal(w.root, modified))
        modified["edition"] = 2
        modified["items"][0]["shop"] = "bread"
        w.reject("scope", "review-feed", "receive-source", seal(w.root, modified))
        modified["items"][0]["shop"] = "tea"
        result = w.do("review-feed", "receive-source", seal(w.root, modified))
        self.assertEqual(result["sequence"], 2)
        w.reopen()
        self.assertTrue(w.do("auditor", "verify-source", {"id": "comments"})["valid"])
        attribution = w.do("auditor", "source-trace", {"review": "review-next"})
        self.assertEqual(attribution["review_source"]["edition"], 2)
        self.assertEqual(attribution["review_source"]["digest"], result["digest"])
        self.assertEqual(w.score()["counted_reviews"], 2)

    def test_signed_delivery_stream_keeps_earlier_batches_after_closing(self):
        w = self.world
        created = make_key(w.root, {"stream": "fulfilled", "edition": 1})
        w.do("admin", "register-stream", {
            "id": "fulfilled", "owner": "order-feed", "kind": "delivery", "shop": "tea",
            "commitment": created["commitment"],
        })
        manifest = {"stream": "fulfilled", "edition": 1, "sequence": 1,
                    "previous": None, "occasion": w.at, "items": [w.delivery()]}
        payload = seal(w.root, manifest)
        w.reject("permissions", "review-feed", "receive-source", payload)
        accepted = w.do("order-feed", "receive-source", payload)
        w.do("admin", "close-stream", {"id": "fulfilled"})
        w.at += 1
        self.assertTrue(w.do("order-feed", "receive-source", payload)["replayed"])
        manifest.update(sequence=2, previous=accepted["digest"], items=[w.delivery("next")], occasion=w.at)
        w.reject("state", "order-feed", "receive-source", seal(w.root, manifest))
        self.assertTrue(w.do("auditor", "verify-source", {"id": "fulfilled"})["valid"])
        w.desk.change("UPDATE deliveries SET service='historical-error' WHERE id='purchase-one'")
        verification = w.do("auditor", "verify-source", {"id": "fulfilled"})
        self.assertFalse(verification["valid"])
        self.assertEqual(verification["errors"][0]["sequence"], 1)

    def test_input_reader_rejects_duplicate_fields_and_nonfinite_numbers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.json"
            path.write_text('{"rating":1,"rating":4}', encoding="utf-8")
            with self.assertRaises(Rejected) as invalid:
                read(path)
            self.assertEqual(invalid.exception.code, "duplicate")
            path.write_text('{"rating":NaN}', encoding="utf-8")
            with self.assertRaises(Rejected):
                read(path)
            path.write_text(json.dumps({"rating": 4}), encoding="utf-8")
            self.assertEqual(read(path), {"rating": 4})
