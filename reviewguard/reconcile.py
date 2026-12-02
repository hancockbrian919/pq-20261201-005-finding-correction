"""复查来源、证据、裁决和贡献索引，定位存档不一致的事实。"""
import json

from . import assess, rules
from .contract import fields, fingerprint, key, number, require


def _assessment(desk, row):
    records = desk.rows("SELECT * FROM assessments WHERE review=? ORDER BY id", row["id"])
    alerts = []
    if not records:
        return [{"kind": "missing-assessment", "review": row["id"]}]
    for record in records:
        data = json.loads(record["evidence"])
        if (data["review"], data["shop"], data["policy"]) != (row["id"], row["shop"], record["policy"]):
            alerts.append({"kind": "assessment-scope", "id": record["id"]})
        if fingerprint(data) != record["digest"] or record["checked"] < row["recorded"]:
            alerts.append({"kind": "assessment-proof", "id": record["id"]})
    return alerts


def _delivery(desk, review):
    if review["delivery"] is None:
        return []
    row = desk.find("SELECT * FROM deliveries WHERE id=?", (review["delivery"],), "凭据")
    changes = desk.rows("""
        SELECT * FROM delivery_corrections WHERE delivery=? ORDER BY recorded,rowid
    """, row["id"])
    state = "confirmed"
    time = row["recorded"]
    alerts = []
    for item in changes:
        payload = json.loads(item["body"])
        if (item["state"] == state or item["recorded"] < time
                or item["state"] != payload["state"] or payload["delivery"] != row["id"]):
            alerts.append({"kind": "delivery-correction", "id": item["id"]})
        state = item["state"]
        time = item["recorded"]
    if state != row["state"] or (row["shop"], row["customer"], row["service"]) != (
            review["shop"], review["customer"], review["service"]):
        alerts.append({"kind": "delivery-binding", "id": row["id"]})
    return alerts


def _decisions(desk, review):
    rows = desk.rows("""
        SELECT c.id,c.closed,c.status,r.assessment,r.disposition,j.body,j.digest,j.decided
        FROM case_reviews r JOIN cases c ON c.id=r.case_id
        LEFT JOIN case_rulings j ON j.case_id=c.id
        WHERE r.review=? ORDER BY c.opened,c.id
    """, review["id"])
    problems = []
    for row in rows:
        if row["status"] == "ruled":
            if row["body"] is None:
                problems.append({"kind": "decision-missing", "id": row["id"]})
                continue
            payload = json.loads(row["body"])
            ruling = payload.get(review["id"], {})
            prior = desk.row("SELECT review,digest,checked FROM assessments WHERE id=?", row["assessment"])
            if (fingerprint(payload) != row["digest"] or row["closed"] != row["decided"]
                    or not prior or prior["review"] != review["id"] or prior["checked"] > row["decided"]
                    or ruling.get("evidence") != prior["digest"] or ruling.get("action") != row["disposition"]):
                problems.append({"kind": "decision-binding", "id": row["id"]})
            if row["disposition"] == "exclude":
                proof = desk.row("""
                    SELECT * FROM case_evidence WHERE case_id=? AND review=? AND digest=?
                """, row["id"], review["id"], ruling.get("source"))
                if (not proof or proof["kind"] not in {"source-disavowed", "service-mismatch"}
                        or proof["recorded"] > row["decided"] or proof["withdrawn"] is not None):
                    problems.append({"kind": "decision-source", "id": row["id"]})
        elif row["disposition"] is not None or row["digest"] is not None:
            problems.append({"kind": "premature-decision", "id": row["id"]})
    return problems


def _appeals(desk, review):
    records = desk.rows("""
        SELECT a.*,c.closed,r.disposition FROM appeals a JOIN cases c ON c.id=a.case_id
        JOIN case_reviews r ON r.case_id=a.case_id AND a.review=r.review WHERE a.review=?
    """, review["id"])
    issues = []
    for row in records:
        ruled = row["state"] == "decided"
        checks = (
            row["disposition"] == "exclude", row["closed"] is not None and row["opened"] >= row["closed"],
            ruled == (row["decided"] is not None and row["decision"] is not None and row["decided_by"] is not None),
            not ruled or row["decided"] >= row["opened"],
        )
        if not all(checks):
            issues.append({"kind": "appeal-binding", "id": row["id"]})
    return issues


def _reopened_on_correction(desk, review):
    return desk.scalar("""
        SELECT 1 FROM review_cases WHERE review=? AND status='ruled' AND action='reopen'
    """, review["id"])


def _review_cases(desk, review):
    records = desk.rows("SELECT * FROM review_cases WHERE review=? ORDER BY opened,id", review["id"])
    issues = []
    for row in records:
        correction = desk.row("SELECT * FROM source_corrections WHERE id=?", row["correction"])
        ruling = desk.row("SELECT * FROM case_rulings WHERE case_id=?", row["case_id"])
        if not correction or not ruling:
            issues.append({"kind": "review-correction-binding", "id": row["id"]})
            continue
        verdict = json.loads(ruling["body"])
        decision = verdict.get(review["id"], {})
        base_ok = (
            row["shop"] == review["shop"] and decision.get("action") == "exclude"
            and decision.get("source") and row["opened"] >= correction["recorded"]
            and row["opened"] >= ruling["decided"] and row["status"] in ("open", "pending", "ruled")
        )
        if not base_ok:
            issues.append({"kind": "review-case-binding", "id": row["id"]})
            continue
        if row["status"] != "ruled":
            continue
        decided_ok = (row["decided"] is not None and row["decided_by"] is not None
                      and row["action"] in ("uphold", "reopen") and row["decided"] >= row["opened"])
        if not decided_ok:
            issues.append({"kind": "review-case-ruling", "id": row["id"]})
            continue
        if row["action"] == "uphold":
            proof = desk.row("""
                SELECT * FROM case_evidence WHERE digest=? AND case_id=? AND review=?
            """, row["source_digest"], row["case_id"], review["id"])
            if (not proof or proof["kind"] not in {"source-disavowed", "service-mismatch"}
                    or proof["withdrawn"] is not None or proof["digest"] == decision.get("source")
                    or desk.scalar("SELECT 1 FROM source_corrections WHERE evidence=? AND state='open'",
                                   proof["id"])):
                issues.append({"kind": "review-case-source", "id": row["id"]})
        elif row["source_digest"] is not None:
            issues.append({"kind": "review-case-source", "id": row["id"]})
    return issues


def _effect(desk, row):
    applied = desk.row("SELECT * FROM effects WHERE review=?", row["id"])
    expected_exclusion = desk.scalar("""
        SELECT 1 FROM case_reviews r JOIN cases c ON c.id=r.case_id
        LEFT JOIN appeals a ON a.case_id=c.id AND a.review=r.review
        WHERE r.review=? AND c.status='ruled' AND r.disposition='exclude'
        AND COALESCE(a.decision,'')<>'reinstate'
    """, row["id"]) and not _reopened_on_correction(desk, row)
    if not applied:
        return [{"kind": "effect-missing", "review": row["id"]}]
    if bool(expected_exclusion) != (applied["reason"] == "case-excluded"):
        return [{"kind": "effect-disposition", "review": row["id"]}]
    if applied["reason"] == "case-excluded" and applied["weight"]:
        return [{"kind": "effect-exclusion", "review": row["id"]}]
    historical_policy = rules.at_revision(desk, applied["policy"])
    possible = {
        "purchase-verified": historical_policy["proof_weight"],
        "purchase-unverified": historical_policy["unverified_weight"],
        "case-excluded": 0,
    }
    if possible.get(applied["reason"]) != applied["weight"]:
        return [{"kind": "effect-policy", "review": row["id"]}]
    return []


def inspect(desk, actor, _at, body):
    fields(body, ("shop",), ("limit", "after"))
    shop = desk.shop(body["shop"])["id"]
    actor.scope(shop)
    limit = number(body.get("limit", 25), "核对页长", 1, 100)
    after = key(body["after"], "游标") if "after" in body else ""
    rows = desk.rows("SELECT * FROM reviews WHERE shop=? AND id>? ORDER BY id LIMIT ?", shop, after, limit+1)
    problems = []
    for row in rows[:limit]:
        fields_to_check = ("id", "shop", "delivery", "customer", "service", "stars", "comment", "observed")
        if fingerprint({k: row[k] for k in fields_to_check}) != row["fingerprint"]:
            problems.append({"kind": "review-digest", "review": row["id"]})
        for check in (_assessment, _delivery, _decisions, _appeals, _review_cases, _effect):
            try:
                problems.extend(check(desk, row))
            except (KeyError, ValueError, TypeError) as error:
                problems.append({"kind": "invalid-stored-fact", "review": row["id"], "check": check.__name__,
                                 "error": type(error).__name__})
    return {"shop": shop, "valid": not problems, "checks": min(limit, len(rows)), "issues": problems,
            "next": rows[limit-1]["id"] if len(rows)>limit else None}


def explain(desk, actor, at, body):
    fields(body, ("review",))
    review = assess._load(desk, actor, body["review"])
    assessments = _assessment(desk, review)
    delivery = _delivery(desk, review)
    decisions = _decisions(desk, review)
    appeals = _appeals(desk, review)
    effect = _effect(desk, review)
    identifiers = {
        "review": review["id"], "shop": review["shop"], "digest": review["fingerprint"],
        "checked": at, "diagnostics": {
            "assessments": assessments, "purchase": delivery, "decisions": decisions,
            "appeals": appeals, "review_cases": _review_cases(desk, review), "effects": effect,
        },
    }
    return {**identifiers, "valid": not any(identifiers["diagnostics"].values())}


def policy_usage(desk, actor, _at, body):
    fields(body, ("shop",), ("revision", "limit", "after"))
    shop = desk.shop(body["shop"])["id"]
    actor.scope(shop)
    revision = number(body["revision"], "规则版次", 1) if "revision" in body else None
    if revision is not None:
        rules.at_revision(desk, revision)
    size = number(body.get("limit", 25), "页长", 1, 100)
    after = key(body["after"], "评价游标") if "after" in body else ""
    rows = desk.rows("""
        SELECT q.id AS review,e.policy,e.weight,e.reason,e.changed,e.version
        FROM reviews q JOIN effects e ON e.review=q.id
        WHERE q.shop=? AND q.id>? AND (? IS NULL OR e.policy=?) ORDER BY q.id LIMIT ?
    """, shop, after, revision, revision, size+1)
    return {"shop": shop, "items": rows[:size], "next": rows[size-1]["review"] if len(rows)>size else None}
