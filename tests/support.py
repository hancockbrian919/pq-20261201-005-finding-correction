import tempfile
from pathlib import Path

from reviewguard.cli import operate
from reviewguard.contract import Rejected
from reviewguard.demo import bootstrap
from reviewguard.ledger import Desk


class World:
    def __init__(self, test):
        self.test = test
        self.temp = tempfile.TemporaryDirectory()
        test.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "desk"
        self.at = 10_000
        bootstrap(self.root, self.at)
        self.desk = Desk(self.root)
        test.addCleanup(self.close)

    def close(self):
        self.desk.db.close()

    def reopen(self):
        self.close()
        self.desk = Desk(self.root)

    def do(self, actor, command, data=None):
        return operate(self.desk, actor, command, data or {}, self.at)

    def reject(self, code, actor, command, data=None):
        with self.test.assertRaises(Rejected) as context:
            self.do(actor, command, data)
        self.test.assertEqual(context.exception.code, code)

    def delivery(self, suffix="one", shop="tea", completed=None):
        return {
            "id": f"purchase-{suffix}",
            "shop": shop, "customer": f"customer-{suffix}", "service": "visit",
            "completed": self.at - 40 if completed is None else completed,
        }

    def review(self, suffix="one", shop="tea", stars=2, verified=False, **overrides):
        data = self.delivery(suffix, shop)
        review = {
            "id": f"review-{suffix}", "shop": shop, "customer": data["customer"],
            "service": "visit", "stars": stars, "comment": "排队约十分钟",
            "observed": self.at,
        }
        if verified:
            self.do("order-feed", "register-delivery", data)
            review["delivery"] = data["id"]
        return {**review, **overrides}

    def receive(self, suffix="one", **options):
        return self.do("review-feed", "receive-review", self.review(suffix, **options))

    def cluster(self, verified=False):
        entries = [self.review(letter, verified=verified, stars=stars)
                   for letter, stars in zip(("one", "two", "three"), (1, 3, 5))]
        return self.do("review-feed", "receive-batch", {"id": "cluster-intake", "reviews": entries})

    def open(self, targets=("review-one",)):
        return self.do("investigator", "open-case", {
            "id": "first-case", "shop": "tea", "reviews": list(targets), "purpose": "复核评价来源",
        })

    def evidence(self, result, id_value="proof", kind="source-disavowed", actor="source-check"):
        return self.do(actor, "submit-evidence", {
            "id": id_value, "case": "first-case", "review": result["id"],
            "review_digest": result["fingerprint"], "kind": kind, "observed": self.at,
            "note": "本次现场核查结果",
        })

    def decision(self, opened, proof=None, review="review-one"):
        decisions = []
        for item in opened["evidence"]:
            decision = {"review": item["review"], "evidence": item["digest"],
                        "action": "retain", "basis": "legitimate", "note": "独立查核结论"}
            if proof is not None and item["review"] == review:
                decision.update(action="exclude", basis="verified-ineligible", source=proof["digest"])
            decisions.append(decision)
        return {"id": opened["id"], "decisions": decisions}

    def ruled(self, verified=False):
        if verified:
            results = self.cluster(True)["items"]
            review = next(item for item in results if item["id"] == "review-one")
        else:
            review = self.receive()
        case = self.open()
        evidence = self.evidence(review)
        ruling = self.do("judge", "rule-case", self.decision(case, evidence))
        return review, case, ruling

    def score(self, shop="tea"):
        return self.do("auditor", "score", {"shop": shop})

    def publish(self, id_value, shop="tea"):
        current = self.score(shop)
        return self.do("auditor", "publish-score", {
            "id": id_value, "shop": shop, "cursor": current["cursor"], "previous": current["published"],
        })
