"""来源范围更正演练：两项采用相近证据、支持情况不同的合成裁决。

- review-one 的排除只依赖被来源否认的证据，重核后 reopen，恢复计分并产生新版本；
- review-two 除被否认证据外，还有另一组织的独立凭据，重核后 uphold，继续承认排除。

旧发布件始终保留；仅在重核收口、发布暂停解除后出具新版本。
"""
import tempfile
from pathlib import Path

from .cli import operate
from .contract import encode, require
from .demo import bootstrap
from .ledger import Desk


def exercise(root):
    time = 10_000
    bootstrap(root, time)
    with Desk(root) as desk:
        def run(actor, command, data=None):
            return operate(desk, actor, command, data or {}, time)

        run("admin", "add-member", {"id": "second-source", "organization": "independent-lab",
                                    "role": "intake"})
        run("admin", "add-member", {"id": "review-investigator", "organization": "review-council",
                                    "role": "investigator"})
        current = []
        for index, stars in enumerate((1, 3, 5)):
            run("order-feed", "register-delivery", {
                "id": f"purchase-{index}", "shop": "tea", "customer": f"viewer-{index}",
                "service": "drink", "completed": time - 60})
            current.append(run("review-feed", "receive-review", {
                "id": f"review-{index}", "shop": "tea", "customer": f"viewer-{index}",
                "service": "drink", "stars": stars, "comment": "合成服务体验，等候时间较长",
                "observed": time, "delivery": f"purchase-{index}"}))
        time += 10
        case_one = run("investigator", "open-case", {
            "id": "case-one", "shop": "tea", "reviews": ["review-0"], "purpose": "复核来源线索一"})
        case_two = run("investigator", "open-case", {
            "id": "case-two", "shop": "tea", "reviews": ["review-1"], "purpose": "复核来源线索二"})
        proof_one = run("source-check", "submit-evidence", {
            "id": "proof-one", "case": "case-one", "review": "review-0",
            "review_digest": current[0]["fingerprint"], "kind": "source-disavowed",
            "observed": time, "note": "来源核验回报（一）"})
        proof_two = run("source-check", "submit-evidence", {
            "id": "proof-two", "case": "case-two", "review": "review-1",
            "review_digest": current[1]["fingerprint"], "kind": "source-disavowed",
            "observed": time, "note": "来源核验回报（二，相近结论）"})
        proof_two_alt = run("second-source", "submit-evidence", {
            "id": "proof-two-alt", "case": "case-two", "review": "review-1",
            "review_digest": current[1]["fingerprint"], "kind": "service-mismatch",
            "observed": time, "note": "另一组织独立核验：服务不符"})

        def exclude(case, review_id, proof):
            captured = next(item for item in case["evidence"] if item["review"] == review_id)
            return run("judge", "rule-case", {"id": case["id"], "decisions": [{
                "review": review_id, "evidence": captured["digest"], "action": "exclude",
                "basis": "verified-ineligible", "source": proof["digest"], "note": "依来源证据排除"}]})

        exclude(case_one, "review-0", proof_one)
        exclude(case_two, "review-1", proof_two)
        baseline = run("auditor", "score", {"shop": "tea"})
        require(baseline["counted_reviews"] == 1, "demo", "两项排除后应只剩一条计分")
        before = run("auditor", "publish-score", {
            "id": "before-correction", "shop": "tea",
            "cursor": baseline["cursor"], "previous": None})

        time += 10
        corr_one = run("source-check", "correct-evidence", {
            "id": "correction-one", "evidence": "proof-one", "digest": proof_one["digest"],
            "kind": "scope-revoked", "observed": time,
            "reason": "复查确认该否定结论不适用 review-0 的订单范围"})
        corr_two = run("source-check", "correct-evidence", {
            "id": "correction-two", "evidence": "proof-two", "digest": proof_two["digest"],
            "kind": "scope-revoked", "observed": time,
            "reason": "复查确认该否定结论不适用 review-1 的订单范围"})
        paused = run("auditor", "score", {"shop": "tea"})
        require(paused["paused"] and len(paused["correction_holds"]) == 2, "demo", "更正后应暂停发布")

        time += 10
        rc_one = run("review-investigator", "open-review-case", {
            "id": "review-case-one", "correction": corr_one["id"], "purpose": "重核第一项排除"})
        rc_two = run("review-investigator", "open-review-case", {
            "id": "review-case-two", "correction": corr_two["id"], "purpose": "重核第二项排除"})

        time += 10
        reopened = run("appeal-judge", "rule-review-case", {
            "id": rc_one["opened"][0], "action": "reopen",
            "basis": "唯一依据已被来源否认，无其他独立证据，恢复计分"})
        upheld = run("appeal-judge", "rule-review-case", {
            "id": rc_two["opened"][0], "action": "uphold",
            "basis": "另一组织的 service-mismatch 凭据仍独立成立，继续排除",
            "source": proof_two_alt["digest"]})
        require(reopened["action"] == "reopen" and upheld["action"] == "uphold",
                "demo", "两项重核处置应分别为 reopen 与 uphold")

        after = run("auditor", "score", {"shop": "tea"})
        require(not after["paused"] and after["counted_reviews"] == 2, "demo", "重核收口后应恢复发布并恢复一条计分")
        released = run("auditor", "publish-score", {
            "id": "after-correction", "shop": "tea", "cursor": after["cursor"],
            "previous": before["digest"]})
        historical = run("auditor", "export-score", {"id": before["id"]})
        require(historical["publication"]["score"]["counted_reviews"] == 1, "demo", "更正改写了旧评分")
        audit = run("auditor", "verify-shop", {"shop": "tea"})
        require(audit["valid"], "demo", "重核后历史账未通过核验")
        return {
            "before_correction": baseline["counted_reviews"],
            "reopened": "review-0", "upheld": "review-1",
            "after_review": after["counted_reviews"],
            "historical_release": before["digest"], "new_release": released["digest"],
        }


def main():
    with tempfile.TemporaryDirectory(prefix="review-correction-") as folder:
        print(encode(exercise(Path(folder) / "desk")))


if __name__ == "__main__":
    main()
