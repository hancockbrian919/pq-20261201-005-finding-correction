"""从独立合成事实开始办理异常发现、裁决、发布及申诉。"""
import tempfile
from pathlib import Path

from . import publication, rules
from .audit import verify_segment
from .cli import operate
from .contract import encode, require
from .ledger import Desk


def bootstrap(root, at):
    Desk.create(root, {"admin": "admin", "organization": "trust-desk"})
    with Desk(root) as desk:
        def command(name, data):
            return operate(desk, "admin", name, data, at)

        command("install-policy", rules.DEFAULT)
        command("add-shop", {"id": "tea", "organization": "merchant-a", "name": "合成街角茶馆"})
        command("add-shop", {"id": "bread", "organization": "merchant-b", "name": "合成河边面包房"})
        for id_value, organization, role, shop in (
            ("order-feed", "fulfillment", "intake", None),
            ("review-feed", "community", "intake", None),
            ("source-check", "source-verification", "intake", None),
            ("investigator", "intake-audit", "investigator", None),
            ("judge", "review-board", "adjudicator", None),
            ("appeal-judge", "second-board", "adjudicator", None),
            ("auditor", "accounting", "auditor", None),
            ("seller", "merchant-a", "seller", "tea"),
        ):
            body = {"id": id_value, "organization": organization, "role": role}
            if shop:
                body["shop"] = shop
            command("add-member", body)


def exercise(root):
    time = 10_000
    bootstrap(root, time)
    with Desk(root) as desk:
        def run(actor, command, data=None):
            return operate(desk, actor, command, data or {}, time)

        for index in range(3):
            run("order-feed", "register-delivery", {
                "id": f"purchase-{index}", "shop": "tea", "customer": f"viewer-{index}",
                "service": "drink", "completed": time - 60,
            })
        current = [
            {"id": f"review-{index}", "shop": "tea", "customer": f"viewer-{index}", "service": "drink",
             "stars": stars, "comment": "合成服务体验，等候时间较长", "observed": time,
             "delivery": f"purchase-{index}"}
            for index, stars in enumerate((1, 3, 5))
        ]
        received = run("review-feed", "receive-batch", {"id": "first-intake", "reviews": current})
        require(all(item["weight"] == 4 for item in received["items"]), "demo", "已核评价权重不符")
        queue = run("investigator", "review-queue", {"shop": "tea"})
        require(all("similar-evidence" in item["signals"] for item in queue["items"]),
                "demo", "相似线索没有进入复核")
        initial = run("auditor", "score", {"shop":"tea"})
        first = run("auditor", "publish-score", {
            "id": "initial", "shop": "tea", "cursor": initial["cursor"], "previous": None,
        })
        time += 10
        opened = run("investigator", "open-case", {
            "id": "verify-cluster", "shop":"tea", "reviews": [item["id"] for item in current],
            "purpose": "检查同一时间段的相似来件",
        })
        require(run("auditor", "score", {"shop":"tea"})["cursor"] == initial["cursor"],
                "demo", "仅有相似性时不应改动评分")
        verified = run("source-check", "submit-evidence", {
            "id": "individual-proof", "case": opened["id"], "review": "review-1",
            "review_digest": received["items"][1]["fingerprint"], "kind": "source-disavowed",
            "observed": time, "note": "演练来件的来源核验回报",
        })
        decisions = []
        for captured in opened["evidence"]:
            target = captured["review"]
            item = {"review": target, "evidence": captured["digest"], "action": "retain",
                    "basis": "legitimate", "note": "对该条核查后独立确认"}
            if target == "review-1":
                item.update(action="exclude", basis="verified-ineligible", source=verified["digest"])
            decisions.append(item)
        adjudicated = run("judge", "rule-case", {"id": opened["id"], "decisions": decisions})
        interim = run("auditor", "score", {"shop":"tea"})
        require(interim["counted_reviews"] == 2 and interim["weight"] == 8,
                "demo", "裁决没有准确影响单条评价")
        middle = run("auditor", "publish-score", {
            "id": "after-ruling", "shop": "tea", "cursor": interim["cursor"], "previous": first["digest"],
        })
        time += 12
        appeal = run("review-feed", "submit-appeal", {
            "id": "clarification", "case": opened["id"], "review": "review-1", "reason": "取得新的来源核验记录",
        })
    with Desk(root) as desk:
        run("appeal-judge", "decide-appeal", {
            "id": appeal["id"], "original": adjudicated["digest"], "action": "reinstate",
            "basis": "独立复核确认原来件应恢复计分，消费依据仍匹配",
        })
        final = run("auditor", "score", {"shop":"tea"})
        require(final["weighted"] == initial["weighted"] and final["counted_reviews"] == 3,
                "demo", "申诉复核未恢复原评价贡献")
        last = run("auditor", "publish-score", {
            "id": "after-appeal", "shop": "tea", "cursor": final["cursor"], "previous": middle["digest"],
        })
        historical = run("seller", "export-score", {"id": middle["id"]})
        proof = publication.verify({"envelope": historical, "expected": middle["digest"], "shop":"tea"})
        require(proof["score"]["counted_reviews"] == 2, "demo", "更正改写了旧评分")
        journal = run("auditor", "audit-segment")
        end = verify_segment(journal["segment"])
        audit = run("auditor", "verify-shop", {"shop":"tea"})
        require(audit["valid"] and audit["journal"] == end, "demo", "历史账或审计链未通过独立核验")
        return {"before": initial["counted_reviews"], "after_exclusion": interim["counted_reviews"],
                "after_appeal": final["counted_reviews"], "publication": last["digest"], "audited": end["seq"]}


def main():
    with tempfile.TemporaryDirectory(prefix="review-integrity-") as folder:
        print(encode(exercise(Path(folder) / "desk")))


if __name__ == "__main__":
    main()
