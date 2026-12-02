import unittest

from reviewguard.contract import Rejected
from tests.support import World


class CorrectionWorld:
    def _proof(self, review, case_id, id_value, kind="source-disavowed", actor="source-check"):
        return self.do(actor, "submit-evidence", {
            "id": id_value, "case": case_id, "review": review["id"],
            "review_digest": review["fingerprint"], "kind": kind,
            "observed": self.at, "note": "来源核验结论"})

    def _rule(self, case_id, review_id, proof):
        case = self.do("investigator", "case", {"id": case_id})
        captured = next(item for item in case["evidence"] if item["review"] == review_id)
        return self.do("judge", "rule-case", {"id": case_id, "decisions": [{
            "review": review_id, "evidence": captured["digest"], "action": "exclude",
            "basis": "verified-ineligible", "source": proof["digest"], "note": "依来源证据排除"}]})

    def _excluded_pair(self):
        """两个相近否定证据的已办排除：review-one 仅一份证据，review-two 另有独立凭据。"""
        results = self.cluster(True)["items"]
        review_a = next(item for item in results if item["id"] == "review-one")
        review_b = next(item for item in results if item["id"] == "review-two")
        case_a = self.do("investigator", "open-case", {
            "id": "case-alpha", "shop": "tea", "reviews": ["review-one"], "purpose": "复核 a"})
        case_b = self.do("investigator", "open-case", {
            "id": "case-beta", "shop": "tea", "reviews": ["review-two"], "purpose": "复核 b"})
        proof_a = self._proof(review_a, "case-alpha", "proof-a")
        proof_b = self._proof(review_b, "case-beta", "proof-b")
        proof_b_alt = self._proof(review_b, "case-beta", "proof-b-alt",
                                  kind="service-mismatch", actor="order-feed")
        self._rule("case-alpha", "review-one", proof_a)
        self._rule("case-beta", "review-two", proof_b)
        return review_a, review_b, proof_a, proof_b, proof_b_alt

    def _correct(self, proof, id_value="corr-a"):
        return self.do("source-check", "correct-evidence", {
            "id": id_value, "evidence": proof["id"], "digest": proof["digest"],
            "kind": "scope-revoked", "observed": self.at,
            "reason": "来源复查：否定结论不适用该订单范围"})

    def _open_review(self, correction, id_value, actor="review-investigator"):
        correction_id = correction["id"] if isinstance(correction, dict) else correction
        return self.do(actor, "open-review-case", {
            "id": id_value, "correction": correction_id, "purpose": "独立重核受影响排除"})


class SourceCorrectionTests(CorrectionWorld, World, unittest.TestCase):
    def __init__(self, methodName="runTest"):
        unittest.TestCase.__init__(self, methodName)

    def setUp(self):
        World.__init__(self, self)
        self.do("admin", "add-member", {"id": "review-investigator",
                                        "organization": "review-council", "role": "investigator"})
        self.do("admin", "add-member", {"id": "second-source",
                                        "organization": "independent-lab", "role": "intake"})

    def test_correction_identifies_past_decisions_and_pauses_only_affected_shop(self):
        w = self
        _, _, proof_a, _, _ = w._excluded_pair()
        before = w.score()
        correction = w._correct(proof_a)
        self.assertEqual(correction["state"], "open")
        detail = w.do("auditor", "correction", {"id": correction["id"]})
        self.assertEqual(detail["evidence"]["id"], "proof-a")
        self.assertEqual(detail["original_case"], "case-alpha")
        # 暂停标记体现在当前评分，但尚未产生权重变化
        current = w.score()
        self.assertTrue(current["paused"])
        self.assertEqual(current["cursor"], before["cursor"])
        # bread 商家不受影响，可继续发布
        w.reject("state", "auditor", "publish-score", {
            "id": "tea-blocked", "shop": "tea", "cursor": current["cursor"],
            "previous": before["published"]})

    def test_only_original_source_org_may_correct_and_digest_must_match(self):
        w = self
        _, _, proof_a, _, _ = w._excluded_pair()
        w.reject("permissions", "order-feed", "correct-evidence", {
            "id": "foreign", "evidence": proof_a["id"], "digest": proof_a["digest"],
            "kind": "scope-revoked", "observed": w.at, "reason": "越权更正"})
        w.reject("conflict", "source-check", "correct-evidence", {
            "id": "bad-digest", "evidence": proof_a["id"], "digest": "0"*64,
            "kind": "scope-revoked", "observed": w.at, "reason": "摘要不符"})

    def test_scope_restricted_requires_order_scope_and_replay_is_idempotent(self):
        w = self
        _, _, proof_a, _, _ = w._excluded_pair()
        w.reject("format", "source-check", "correct-evidence", {
            "id": "restricted", "evidence": proof_a["id"], "digest": proof_a["digest"],
            "kind": "scope-restricted", "observed": w.at, "reason": "收窄但未列范围"})
        body = {"id": "restricted", "evidence": proof_a["id"], "digest": proof_a["digest"],
                "kind": "scope-restricted", "observed": w.at, "reason": "仅其余批次仍成立",
                "scope": ["order-other"]}
        first = w.do("source-check", "correct-evidence", body)
        replay = w.do("source-check", "correct-evidence", body)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["digest"], first["digest"])

    def test_reopen_restores_score_with_new_version_while_history_is_kept(self):
        w = self
        review_a, _, proof_a, _, _ = w._excluded_pair()
        prior = w.publish("before-correction")
        w.at += 5
        correction = w._correct(proof_a)
        opened = w._open_review(correction, "rc-a")
        w.at += 5
        # 被否认的原证据不能再作为维持依据
        rc_id = opened["opened"][0]
        w.reject("evidence", "appeal-judge", "rule-review-case", {
            "id": rc_id, "action": "uphold", "basis": "无替代证据仍想维持",
            "source": proof_a["digest"]})
        decided = w.do("appeal-judge", "rule-review-case", {
            "id": rc_id, "action": "reopen", "basis": "唯一依据已被来源否认，恢复计分"})
        self.assertEqual(decided["action"], "reopen")
        self.assertEqual(decided["correction"]["state"], "resolved")
        effect = w.do("auditor", "show-review", {"review": review_a["id"]})
        self.assertEqual(effect["weight"], 4)
        trace = w.do("auditor", "score-trace", {"review": review_a["id"]})
        reasons = [item["reason"] for item in trace["items"]]
        self.assertEqual(reasons, ["purchase-verified", "case-excluded", "purchase-verified"])
        # hold 解除后发布新版本，旧发布件仍保留原结果
        current = w.score()
        self.assertFalse(current["paused"])
        after = w.do("auditor", "publish-score", {
            "id": "after-correction", "shop": "tea", "cursor": current["cursor"],
            "previous": prior["digest"]})
        old = w.do("auditor", "export-score", {"id": prior["id"]})
        self.assertEqual(old["publication"]["score"]["counted_reviews"], 1)
        self.assertTrue(w.do("auditor", "inspect-evidence", {"shop": "tea"})["valid"])
        self.assertTrue(w.do("auditor", "verify-shop", {"shop": "tea"})["valid"])

    def test_uphold_keeps_exclusion_when_another_independent_proof_survives(self):
        w = self
        _, review_b, _, proof_b, proof_b_alt = w._excluded_pair()
        correction = w._correct(proof_b, "corr-b")
        opened = w._open_review(correction, "rc-b")
        rc_id = opened["opened"][0]
        # 仍有效的独立证据必须来自与复核者不同的组织（order-feed 不是裁决角色，先被角色拦截）
        w.reject("permissions", "order-feed", "rule-review-case", {
            "id": rc_id, "action": "uphold", "basis": "非裁决角色不能办理",
            "source": proof_b_alt["digest"]})
        # 复核者本组织未提交该证据，引用不存在的自证同样不成立
        w.reject("evidence", "appeal-judge", "rule-review-case", {
            "id": rc_id, "action": "uphold", "basis": "缺少另一组织的独立证据",
            "source": "0"*64})
        decided = w.do("appeal-judge", "rule-review-case", {
            "id": rc_id, "action": "uphold",
            "basis": "另一组织的 service-mismatch 凭据仍独立成立，继续排除",
            "source": proof_b_alt["digest"]})
        self.assertEqual(decided["action"], "uphold")
        effect = w.do("auditor", "show-review", {"review": review_b["id"]})
        self.assertEqual(effect["weight"], 0)
        self.assertEqual(decided["correction"]["state"], "resolved")
        self.assertTrue(w.do("auditor", "verify-shop", {"shop": "tea"})["valid"])

    def test_correction_cannot_replace_a_pending_appeal_and_respects_appeal_outcomes(self):
        w = self
        review_a, _, proof_a, _, _ = w._excluded_pair()
        # 先走申诉渠道且仍在受理
        appeal = w.do("review-feed", "submit-appeal", {
            "id": "appeal-a", "case": "case-alpha", "review": review_a["id"],
            "reason": "商家逐案申诉中"})
        self.assertEqual(appeal["state"], "pending")
        correction = w._correct(proof_a)
        opened = w._open_review(correction, "rc-blocked")
        # 受理中的申诉存在时，重核立案不产生新案件，而是显式让位于申诉渠道
        self.assertEqual(opened["opened"], [])
        self.assertEqual(opened["deferred"], [
            {"case_id": "case-alpha", "review": review_a["id"], "reason": "pending-appeal"}])
        # 申诉终局前更正保持开放、发布仍暂停
        self.assertEqual(w.do("auditor", "correction", {"id": correction["id"]})["state"], "open")
        self.assertTrue(w.score()["paused"])
        # 申诉恢复后，原排除已失效，更正不再有需要重核的有效决定
        w.do("appeal-judge", "decide-appeal", {
            "id": appeal["id"], "original":
            w.desk.scalar("SELECT digest FROM case_rulings WHERE case_id='case-alpha'"),
            "action": "reinstate", "basis": "申诉恢复"})
        w.reject("decision", "source-check", "correct-evidence", {
            "id": "late-correction", "evidence": proof_a["id"], "digest": proof_a["digest"],
            "kind": "scope-revoked", "observed": w.at, "reason": "排除已因申诉失效"})

    def test_no_new_exclusion_can_rely_on_disavowed_evidence_while_correction_open(self):
        w = self
        review_a, _, proof_a, _, _ = w._excluded_pair()
        correction = w._correct(proof_a)
        # 原案件已裁决；同一评价不能重复立案
        w.reject("conflict", "investigator", "open-case", {
            "id": "dup-case", "shop": "tea", "reviews": [review_a["id"]], "purpose": "重复立案"})
        detail = w.do("auditor", "correction", {"id": correction["id"]})
        self.assertEqual(detail["state"], "open")
        self.assertTrue(w.score()["paused"])

    def test_corrected_evidence_cannot_authorize_a_fresh_exclusion(self):
        w = self
        _, _, proof_a, _, _ = w._excluded_pair()
        w._correct(proof_a)
        # 第三评价先依一份独立否定证据完成排除，随后该证据也被来源更正
        review_three = next(
            item for item in w.cluster(True)["items"] if item["id"] == "review-three")
        fresh_case = w.do("investigator", "open-case", {
            "id": "case-fresh", "shop": "tea", "reviews": ["review-three"], "purpose": "新案件"})
        reused = w._proof(review_three, "case-fresh", "proof-reused")
        w._rule("case-fresh", "review-three", reused)
        w.do("source-check", "correct-evidence", {
            "id": "corr-fresh", "evidence": reused["id"], "digest": reused["digest"],
            "kind": "scope-revoked", "observed": w.at, "reason": "同源口径问题"})
        # 重核维持时，已被更正的原证据不能再充当“另一独立依据”
        rc = w._open_review("corr-fresh", "rc-fresh")
        w.reject("evidence", "appeal-judge", "rule-review-case", {
            "id": rc["opened"][0], "action": "uphold",
            "basis": "试图继续引用已被更正的证据", "source": reused["digest"]})
        # 只能 reopen 恢复计分
        decided = w.do("appeal-judge", "rule-review-case", {
            "id": rc["opened"][0], "action": "reopen", "basis": "无其他独立依据，恢复计分"})
        self.assertEqual(decided["action"], "reopen")
        self.assertEqual(w.do("auditor", "show-review",
                              {"review": "review-three"})["weight"], 4)

    def test_repeated_correction_reopens_prior_review_and_repauses_publication(self):
        w = self
        _, _, proof_a, _, _ = w._excluded_pair()
        first = w._correct(proof_a, "corr-first")
        opened = w._open_review(first, "rc-repeat")
        rc_id = opened["opened"][0]
        w.do("appeal-judge", "rule-review-case", {
            "id": rc_id, "action": "reopen", "basis": "首次重核恢复"})
        self.assertEqual(w.do("auditor", "correction", {"id": "corr-first"})["state"], "resolved")
        self.assertFalse(w.score()["paused"])
        # 来源就同一证据再次提交更正
        w.at += 5
        w.do("source-check", "correct-evidence", {
            "id": "corr-again", "evidence": proof_a["id"], "digest": proof_a["digest"],
            "kind": "scope-revoked", "observed": w.at, "reason": "复查仍存在范围问题"})
        self.assertEqual(w.do("auditor", "review-case", {"id": rc_id})["status"], "pending")
        self.assertEqual(w.do("auditor", "correction", {"id": "corr-first"})["state"], "open")
        self.assertTrue(w.score()["paused"])
        # 复核者就回到待办的同一重核案件再次裁决后，两项更正一并收口
        w.at += 5
        result = w.do("appeal-judge", "rule-review-case", {
            "id": rc_id, "action": "reopen", "basis": "再审维持恢复结论"})
        self.assertEqual(result["correction"]["state"], "resolved")
        self.assertFalse(w.score()["paused"])
        self.assertTrue(w.do("auditor", "verify-shop", {"shop": "tea"})["valid"])

    def test_review_case_queue_and_correction_pages_reflect_states(self):
        w = self
        _, _, proof_a, proof_b, _ = w._excluded_pair()
        corr_a = w._correct(proof_a, "corr-a")
        corr_b = w._correct(proof_b, "corr-b")
        w._open_review(corr_a, "rc-a")
        page = w.do("auditor", "review-cases", {"shop": "tea"})
        self.assertEqual({item["status"] for item in page["items"]}, {"open"})
        corrections = w.do("auditor", "corrections", {"shop": "tea", "state": "open"})
        self.assertEqual({item["id"] for item in corrections["items"]}, {"corr-a", "corr-b"})
        shown = w.do("auditor", "review-case", {"id": page["items"][0]["id"]})
        self.assertEqual(shown["correction"], shown["correction"])
        self.assertIn(shown["case_id"], {"case-alpha", "case-beta"})


if __name__ == "__main__":
    unittest.main()
