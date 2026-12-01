import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from reviewguard.audit import verify_segment
from reviewguard.cli import operate
from reviewguard.contract import Rejected, encode
from reviewguard.demo import exercise
from reviewguard.ledger import Desk
from reviewguard.notices import verify
from reviewguard.rules import DEFAULT
from tests.support import World


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.world = World(self)

    def test_compare_and_notify_real_published_changes_without_exposing_comments(self):
        w = self.world
        w.receive("a", stars=1)
        initial = w.publish("initial")
        w.at += 1
        w.receive("b", stars=5, verified=True)
        later = w.publish("later")
        issued = w.do("auditor", "issue-notice", {"id": "for-seller", "publication": "later",
                                                   "expected": later["digest"]})
        notice = w.do("seller", "notice", {"id": issued["id"]})
        self.assertIsNone(notice["received"])
        self.assertEqual(notice["notice"]["previous_digest"], initial["digest"])
        self.assertEqual(notice["notice"]["before"]["rating"], "1.00")
        self.assertEqual(notice["notice"]["after"]["rating"], "4.20")
        self.assertNotIn("排队", encode(notice))
        self.assertTrue(verify({"notice": notice["notice"], "expected": notice["digest"]})["valid"])
        w.reject("integrity", "seller", "ack-notice", {"id": issued["id"], "digest": "0"*64})
        receipt = w.do("seller", "ack-notice", {"id": issued["id"], "digest": issued["digest"]})
        self.assertFalse(receipt["replayed"])
        self.assertTrue(w.do("seller", "ack-notice", {"id": issued["id"], "digest": issued["digest"]})["replayed"])
        self.assertEqual(w.do("auditor", "notice", {"id": issued["id"]})["acknowledgments"],
                         [{"recipient": "seller", "at": w.at}])

    def test_cannot_publish_stale_cursor_or_fork_previous_commitment(self):
        w = self.world
        w.receive("a")
        stale = w.score()["cursor"]
        w.receive("b")
        w.reject("stale", "auditor", "publish-score", {"id": "outdated", "shop": "tea",
                                                         "cursor": stale, "previous": None})
        barrier = Barrier(2)
        position = w.score()["cursor"]
        now, root = w.at, w.root

        def issue(name):
            with Desk(root) as desk:
                barrier.wait(timeout=5)
                try:
                    return operate(desk, "auditor", "publish-score",
                                   {"id": name, "shop": "tea", "cursor": position, "previous": None}, now)
                except Rejected as error:
                    return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(issue, ("alpha", "beta")))
        self.assertEqual(sum(item == "conflict" for item in results), 1)
        self.assertEqual(w.desk.scalar("SELECT COUNT(*) FROM releases"), 1)
        answer = next(value for value in results if isinstance(value, dict))
        self.assertEqual(w.score()["published"], answer["digest"])

    def test_reweight_uses_independent_current_plan_and_keeps_excluded_weight_at_zero(self):
        w = self.world
        w.ruled(True)
        before = w.publish("before")
        w.at += 5
        w.do("admin", "install-policy", {**DEFAULT, "revision": 2, "proof_weight": 6})
        plan = w.do("investigator", "preview-reweight", {"shop": "tea"})
        self.assertEqual(plan["weight_change"], 4)
        selection = {"id": "weight-plan", "shop": "tea", "expected": plan["digest"]}
        req = w.do("investigator", "request-reweight", selection)
        w.at += 1
        w.receive("new", stars=3)
        w.reject("stale", "auditor", "commit-reweight", {"id": req["id"], "expected": req["digest"]})
        w.do("investigator", "cancel-reweight", {"id": req["id"], "expected": req["digest"]})
        fresh = w.do("investigator", "preview-reweight", {"shop": "tea"})
        request = w.do("investigator", "request-reweight", {**selection, "id": "new-plan", "expected": fresh["digest"]})
        commit = {"id": request["id"], "expected": request["digest"]}
        w.do("auditor", "commit-reweight", commit)
        self.assertTrue(w.do("auditor", "commit-reweight", commit)["replayed"])
        self.assertEqual(w.score()["weight"], 13)
        self.assertEqual(w.do("auditor", "show-review", {"review": "review-one"})["weight"], 0)
        w.publish("after")
        history = w.do("seller", "score-changes", {"prior": "before", "next": "after", "limit": 1})
        self.assertEqual(history["prior"]["weight"], 8)
        self.assertEqual(history["later"]["weight"], 13)
        self.assertTrue(history["next"])
        self.assertTrue(w.do("auditor", "verify-shop", {"shop": "tea"})["valid"])
        self.assertEqual(w.do("seller", "export-score", {"id": "before"})["digest"], before["digest"])

    def test_shadow_analysis_does_not_alter_score_weight_or_policy(self):
        w = self.world
        w.ruled(True)
        before = w.score()
        candidate = {**DEFAULT, "revision": 2, "proof_weight": 5, "cohort_minimum": 4}
        assessed = w.do("investigator", "shadow-policy", {"shop": "tea", "candidate": candidate})
        self.assertEqual(assessed["summary"]["newly_untracked_excluded"], ["review-one"])
        self.assertEqual(assessed["summary"]["history_labels"]["excluded"], 1)
        self.assertEqual(assessed["weighted_difference"], 8)
        self.assertEqual(w.score(), before)
        current = w.do("auditor", "policy")
        self.assertEqual(current["policy"]["revision"], 1)

    def test_audit_reconciles_history_and_detects_separate_corruption(self):
        w = self.world
        w.receive()
        w.publish("first")
        a = w.do("auditor", "audit-segment", {"limit": 3})
        b = w.do("auditor", "audit-segment", {"after": a["next"]})
        self.assertEqual(b["segment"]["prior"], a["end"]["digest"])
        check = w.do("auditor", "verify-shop", {"shop": "tea"})
        self.assertEqual(check["journal"], verify_segment(b["segment"]))
        self.assertTrue(check["valid"])
        w.desk.change("UPDATE effects SET weight=99 WHERE review='review-one'")
        check = w.do("auditor", "verify-shop", {"shop": "tea"})
        self.assertFalse(check["valid"])
        self.assertEqual(check["issues"], [{"kind": "score-effect", "review": "review-one"}])
        detail = w.do("auditor", "explain-evidence", {"review": "review-one"})
        self.assertEqual(detail["diagnostics"]["effects"], [{"kind": "effect-policy", "review": "review-one"}])

    def test_cli_keeps_business_queries_local_and_refuses_output_overwrite(self):
        w = self.world
        w.receive()
        at = Path(w.temp.name)
        body, output = at/"input.json", at/"output.json"
        body.write_text(json.dumps({"shop": "tea"}), encoding="utf-8")
        command = [sys.executable, "-B", "-m", "reviewguard", "score", "--root", str(w.root),
                   "--actor", "seller", "--input", str(body), "--output", str(output)]
        result = subprocess.run(command, check=True, capture_output=True, timeout=8)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(json.loads(output.read_text())["counted_reviews"], 1)
        self.assertEqual(os.stat(output).st_mode & 0o777, 0o600)
        repeated = subprocess.run(command, check=False, capture_output=True, timeout=8)
        self.assertEqual(json.loads(repeated.stderr)["error"], "exists")
        self.assertEqual(json.loads(output.read_text())["weight"], 1)

    def test_end_to_end_demo_runs_real_transitions(self):
        result = exercise(Path(self.world.temp.name) / "independent")
        self.assertEqual([result[key] for key in ("before", "after_exclusion", "after_appeal")], [3, 2, 3])
        self.assertGreaterEqual(result["audited"], 25)

    def test_same_second_policy_change_does_not_reinterpret_committed_weight(self):
        w = self.world
        w.receive("verified", verified=True)
        old = w.publish("legacy")
        w.do("admin", "install-policy", {**DEFAULT, "revision": 2, "proof_weight": 6})
        usage = w.do("auditor", "policy-usage", {"shop": "tea", "revision": 1})
        self.assertEqual(usage["items"][0]["weight"], 4)
        self.assertTrue(w.do("auditor", "inspect-evidence", {"shop": "tea"})["valid"])
        preview = w.do("investigator", "preview-reweight", {"shop": "tea"})
        draft = w.do("investigator", "request-reweight", {"id": "upgrade", "shop": "tea", "expected": preview["digest"]})
        w.do("auditor", "commit-reweight", {"id": "upgrade", "expected": draft["digest"]})
        self.assertFalse(w.do("auditor", "policy-usage", {"shop": "tea", "revision": 1})["items"])
        self.assertEqual(w.score()["weight"], 6)
        self.assertEqual(w.do("auditor", "export-score", {"id": old["id"]})["publication"]["score"]["weight"], 4)
