"""用在实际账上留存的合成处置对新审核口径作回归检查。"""
import json
from collections import Counter

from . import assess, effects, publication, rules
from .contract import choice, fields, fingerprint, key, keys, number, require


def _review_rows(desk, actor, at, shop, body):
    if "reviews" in body:
        requested = keys(body["reviews"], "回归评价", 1, 300)
        rows = [assess._load(desk, actor, name) for name in requested]
        require(all(row["shop"] == shop for row in rows), "scope", "回归对象超出指定商家")
        require(all(row["recorded"] <= at for row in rows), "time", "回归对象尚未收到")
        return rows
    rows = desk.rows("SELECT * FROM reviews WHERE shop=? AND recorded<=? ORDER BY id LIMIT 301", shop, at)
    require(0 < len(rows) <= 300, "limit", "请选择有界、有已收评价的回归范围")
    return rows


def _historical_label(desk, row):
    outcome = desk.row("""
        SELECT c.id,r.disposition,u.body FROM cases c JOIN case_reviews r ON r.case_id=c.id
        JOIN case_rulings u ON u.case_id=c.id WHERE r.review=? AND c.status='ruled'
        ORDER BY c.closed DESC,c.id DESC LIMIT 1
    """, row["id"])
    if not outcome:
        return "unlabeled"
    basis = json.loads(outcome["body"])[row["id"]]["basis"]
    if outcome["disposition"] == "exclude":
        appeal = desk.row("SELECT decision,state FROM appeals WHERE case_id=? AND review=?",
                          outcome["id"], row["id"])
        if appeal and appeal["state"] == "pending":
            return "contested"
        if appeal and appeal["decision"] == "reinstate":
            return "retained-on-appeal"
        return "excluded"
    return "retained" if basis == "legitimate" else "unlabeled"


def _comparison(desk, row, at, older, newer):
    historical = _historical_label(desk, row)
    base = assess.evaluate(desk, row, older, at)
    candidate = assess.evaluate(desk, row, newer, at)
    effect = desk.find("SELECT weight,reason,version FROM effects WHERE review=?", (row["id"],), "评分贡献")
    if effect["reason"] == "case-excluded":
        projected = 0
    else:
        projected = newer["proof_weight"] if candidate["purchase"] == "verified" else newer["unverified_weight"]
    return {
        "review": row["id"], "history": historical, "current_weight": effect["weight"],
        "projected_weight": projected, "effect_version": effect["version"],
        "current_purchase": base["purchase"], "candidate_purchase": candidate["purchase"],
        "current_signals": base["signals"], "candidate_signals": candidate["signals"],
        "current_flag": base["requires_review"], "candidate_flag": candidate["requires_review"],
    }


def _aggregate(comparisons):
    labels = Counter()
    transitions = Counter()
    for row in comparisons:
        labels[row["history"]] += 1
        if not row["current_flag"] and row["candidate_flag"]:
            marker = "newly-flagged"
        elif row["current_flag"] and not row["candidate_flag"]:
            marker = "no-longer-flagged"
        elif row["current_flag"]:
            marker = "both-flagged"
        else:
            marker = "neither-flagged"
        transitions[marker] += 1
    high_attention = [
        row["review"] for row in comparisons
        if row["candidate_flag"] and not row["current_flag"]
        and row["history"] in {"retained", "retained-on-appeal"}
    ]
    became_untracked = [
        row["review"] for row in comparisons
        if row["current_flag"] and not row["candidate_flag"] and row["history"] == "excluded"
    ]
    return {"history_labels": dict(labels), "transitions": dict(transitions),
            "newly_flagged_retained": high_attention, "newly_untracked_excluded": became_untracked}


def shadow(desk, actor, at, body):
    fields(body, ("shop", "candidate"), ("reviews", "reference"))
    shop = desk.shop(body["shop"])["id"]
    actor.scope(shop)
    policy = rules.latest(desk, at)
    reference = rules.at_revision(desk, number(body["reference"], "旧规则", 1)) if "reference" in body else policy
    candidate = rules.normalize(body["candidate"])
    require(candidate["unverified_weight"] <= candidate["proof_weight"], "policy", "候选权重设置不合规")
    require(candidate["revision"] > reference["revision"], "policy", "候选规则必须晚于参考规则")
    rows = _review_rows(desk, actor, at, shop, body)
    compared = [_comparison(desk, row, at, reference, candidate) for row in rows]
    return {
        "shop": shop, "reference_digest": fingerprint(reference), "candidate_digest": fingerprint(candidate),
        "score_cursor": publication.last_event(desk, shop), "evaluated": len(rows),
        "weighted_difference": sum((result["projected_weight"] - result["current_weight"]) * row["stars"]
                                   for result, row in zip(compared, rows)),
        "summary": _aggregate(compared), "items": compared,
    }


def compare_published(desk, actor, _at, body):
    fields(body, ("shop", "first", "last"), ("class", "after", "limit"))
    shop = desk.shop(body["shop"])["id"]
    actor.scope(shop)
    first = publication._get(desk, actor, body["first"])
    last = publication._get(desk, actor, body["last"])
    require(first["shop"] == last["shop"] == shop and first["cursor"] < last["cursor"],
            "scope", "两版发布件必须是商家不同时间的记录")
    group = body.get("class")
    if group is not None:
        choice(group, ("appeal", "case", "verification", "other"), "更正类别")
    cursor = number(body.get("after", first["cursor"]), "游标", first["cursor"], last["cursor"])
    limit = number(body.get("limit", 30), "页长", 1, 100)
    current = effects.projection(desk, shop, last["cursor"])
    prior = effects.projection(desk, shop, first["cursor"])
    events = desk.rows("""
        WITH grouped AS (
            SELECT e.*,
                CASE WHEN EXISTS(
                    SELECT 1 FROM appeals a WHERE a.review=e.review AND a.decided=e.recorded AND a.decision='reinstate'
                ) AND e.before_weight=0 AND e.after_weight>0 THEN 'appeal'
                WHEN e.reason='case-excluded' THEN 'case'
                WHEN e.reason IN ('purchase-verified','purchase-unverified') THEN 'verification'
                ELSE 'other' END AS category
            FROM score_events e WHERE shop=? AND seq>? AND seq<=?
        )
        SELECT seq,review,reason,category,before_weight,after_weight,version
        FROM grouped WHERE (? IS NULL OR category=?) ORDER BY seq LIMIT ?
    """, shop, cursor, last["cursor"], group, group, limit+1)
    items = events[:limit]
    return {"shop": shop, "first": first["digest"], "last": last["digest"],
            "score_before": prior["rating"], "score_after": current["rating"], "items": items,
            "next": items[-1]["seq"] if len(events)>limit else None}


def inspect_saved_rule(desk, actor, at, body):
    fields(body, ("shop", "revision"), ("after", "limit"))
    shop = desk.shop(body["shop"])["id"]
    actor.scope(shop)
    revision = number(body["revision"], "历史规则", 1)
    policy = rules.at_revision(desk, revision)
    after = number(body.get("after", 0), "核验序号")
    limit = number(body.get("limit", 25), "页长", 1, 100)
    data = desk.rows("""
        SELECT a.id AS check_id,a.evidence,a.digest,a.checked,q.id AS review_id
        FROM assessments a JOIN reviews q ON q.id=a.review
        WHERE a.policy=? AND q.shop=? AND a.id>? AND a.checked<=?
        ORDER BY a.id LIMIT ?
    """, revision, shop, after, at, limit + 1)
    inspections = []
    for item in data[:limit]:
        row = assess._load(desk, actor, item["review_id"])
        earlier = json.loads(item["evidence"])
        require(fingerprint(earlier) == item["digest"], "integrity", "原核验记录与摘要不符")
        recomputed = assess.evaluate(desk, row, policy, at)
        added = sorted(set(recomputed["related"]) - set(earlier["related"]))
        removed = sorted(set(earlier["related"]) - set(recomputed["related"]))
        inspections.append({
            "assessment": item["check_id"], "review": item["review_id"], "checked": item["checked"],
            "digest": item["digest"],
            "recorded_purchase": earlier["purchase"], "current_purchase": recomputed["purchase"],
            "recorded_signals": earlier["signals"], "current_signals": recomputed["signals"],
            "newly_related": added, "no_longer_related": removed,
        })
    return {"shop": shop, "policy": revision, "items": inspections,
            "next": inspections[-1]["assessment"] if len(data) > limit else None}
