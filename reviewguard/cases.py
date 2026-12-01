"""从检测线索、安全核查及申诉形成有边界的裁决。"""
import json

from . import assess, effects, evidence, rules
from .contract import array, choice, encode, fields, fingerprint, key, keys, number, require, sha, text


def load(desk, actor, id_value):
    record = desk.find("SELECT * FROM cases WHERE id=?", (key(id_value, "案件"),), "案件")
    actor.scope(record["shop"])
    return record


def open_case(desk, actor, at, body):
    fields(body, ("id", "shop", "reviews", "purpose"))
    id_value = key(body["id"], "案件")
    merchant = desk.shop(body["shop"])
    actor.scope(merchant["id"])
    actor.independent(merchant["organization"])
    rule = rules.latest(desk, at)
    proposed = keys(body["reviews"], "复核评价", 1, rule["max_case_reviews"])
    purpose = text(body["purpose"], "立案缘由")
    require(not desk.scalar("SELECT 1 FROM cases WHERE id=?", id_value), "conflict", "案件编号已使用")
    captured = []
    for review_id in proposed:
        review = assess._load(desk, actor, review_id)
        require(review["shop"] == merchant["id"], "scope", "同案评价须属同一商家")
        require(at >= review["recorded"], "time", "案件不能早于证据")
        require(not desk.scalar("""
            SELECT 1 FROM case_reviews r JOIN cases c ON c.id=r.case_id
            WHERE r.review=? AND c.status='open'
        """, review_id), "conflict", "评价已在其他开放案件中")
        require(not desk.scalar("""
            SELECT 1 FROM case_reviews r JOIN cases c ON c.id=r.case_id
            WHERE r.review=? AND c.status='ruled'
        """, review_id), "conflict", "评价已有裁决，应通过申诉办理")
        item = assess.save(desk, review, rule, at)
        require(json.loads(item["evidence"])["requires_review"], "decision", "缺少可复核的异常或消费依据")
        captured.append({"review": review_id, "assessment": item["id"], "digest": item["digest"]})
    desk.change("INSERT INTO cases VALUES (?,?,?,?,?,'open',?,NULL)",
                id_value, merchant["id"], at, actor.id, purpose, rule["revision"])
    for item in captured:
        desk.change("INSERT INTO case_reviews VALUES (?,?,?,NULL)", id_value, item["review"], item["assessment"])
    desk.event(actor, at, "open-case", id_value, shop=merchant["id"], count=len(captured))
    return {"id": id_value, "state": "open", "evidence": captured}


def _required_evidence(desk, case):
    return desk.rows("""
        SELECT r.review, r.assessment,a.digest
        FROM case_reviews r JOIN assessments a ON a.id=r.assessment
        WHERE r.case_id=? ORDER BY r.review
    """, case)


def _judge(desk, actor, case):
    opener = desk.member(case["opened_by"])
    actor.independent(opener["organization"])
    actor.independent(desk.shop(case["shop"])["organization"])


def _normalized_decisions(body):
    items = {}
    for item in array(body, "复核决定", 1, 500):
        fields(item, ("review", "evidence", "action", "basis", "note"), ("source",))
        review = key(item["review"], "评价")
        require(review not in items, "duplicate", "同一案件的评价裁决重复")
        action = choice(item["action"], ("retain", "exclude"), "处置")
        basis = choice(item["basis"], ("legitimate", "insufficient", "verified-ineligible"), "证据结论")
        require((action == "exclude") == (basis == "verified-ineligible"), "decision", "排除评分须明确证实不符合资格")
        source = sha(item["source"], "独立来源证据") if "source" in item else None
        require((action == "exclude") == (source is not None), "evidence", "仅排除决定须引用独立核验证据")
        items[review] = {
            "evidence": sha(item["evidence"], "立案证据"),
            "action": action,
            "source": source,
            "basis": basis,
            "note": text(item["note"], "裁决依据"),
        }
    return items


def rule_case(desk, actor, at, body):
    fields(body, ("id", "decisions"))
    case = load(desk, actor, body["id"])
    _judge(desk, actor, case)
    normalized = _normalized_decisions(body["decisions"])
    stamp = fingerprint(normalized)
    old = desk.row("SELECT * FROM case_rulings WHERE case_id=?", case["id"])
    if old is not None:
        require(old["decided_by"] == actor.id and old["digest"] == stamp, "conflict", "裁决已经另行办理")
        return {"id": case["id"], "digest": stamp, "replayed": True}
    require(case["status"] == "open" and at >= case["opened"], "state", "案件当前不可裁决")
    current_rule = rules.latest(desk, at)
    require(current_rule["revision"] == case["policy"], "stale", "审查规则已更新，请先更新案件依据")
    captured = _required_evidence(desk, case["id"])
    require(set(normalized) == {item["review"] for item in captured}, "decision", "需要逐条裁决全部立案对象")
    for item in captured:
        change = normalized[item["review"]]
        require(change["evidence"] == item["digest"], "integrity", "裁决所指证据不是案件当前版本")
        row = assess._load(desk, actor, item["review"])
        assessment = assess.save(desk, row, current_rule, at)
        require(assessment["id"] == item["assessment"], "stale", "评价证据已变化，请重新核实")
        if change["action"] == "exclude":
            evidence.authorize_exclusion(desk, actor, case["id"], row["id"], at, change["source"])
            effects.apply(desk, row, at, 0, "case-excluded")
        else:
            effects.normal(desk, row, json.loads(assessment["evidence"]), current_rule, at)
        desk.change("UPDATE case_reviews SET disposition=? WHERE case_id=? AND review=?",
                    change["action"], case["id"], item["review"])
    desk.change("INSERT INTO case_rulings VALUES (?,?,?,?,?)", case["id"], actor.id, at, encode(normalized), stamp)
    desk.change("UPDATE cases SET status='ruled',closed=? WHERE id=?", at, case["id"])
    desk.event(actor, at, "rule-case", case["id"], digest=stamp, shop=case["shop"])
    return {"id": case["id"], "digest": stamp, "replayed": False}


def refresh(desk, actor, at, body):
    fields(body, ("id", "previous"))
    case = load(desk, actor, body["id"])
    require(case["status"] == "open" and at >= case["opened"], "state", "案件不可更新")
    actor.independent(desk.shop(case["shop"])["organization"])
    snapshot = _required_evidence(desk, case["id"])
    require(sha(body["previous"], "案件证据摘要") == fingerprint(snapshot), "conflict", "案件依据已由其他人更新")
    current_rule = rules.latest(desk, at)
    for item in snapshot:
        row = assess._load(desk, actor, item["review"])
        found = assess.save(desk, row, current_rule, at)
        desk.change("UPDATE case_reviews SET assessment=? WHERE case_id=? AND review=?",
                    found["id"], case["id"], row["id"])
    desk.change("UPDATE cases SET policy=? WHERE id=?", current_rule["revision"], case["id"])
    digest = fingerprint(_required_evidence(desk, case["id"]))
    desk.event(actor, at, "refresh-case", case["id"], former=body["previous"], current=digest)
    return {"id": case["id"], "digest": digest}


def dismiss(desk, actor, at, body):
    fields(body, ("id", "reason"))
    case = load(desk, actor, body["id"])
    actor.independent(desk.shop(case["shop"])["organization"])
    reason = text(body["reason"], "撤案依据")
    require(case["status"] == "open" and at >= case["opened"], "state", "案件已经收口")
    desk.change("UPDATE cases SET status='dismissed',closed=? WHERE id=?", at, case["id"])
    desk.event(actor, at, "dismiss-case", case["id"], reason=reason)
    return {"id": case["id"], "status": "dismissed"}


def show(desk, actor, _at, body):
    fields(body, ("id",))
    case = load(desk, actor, body["id"])
    evidence = _required_evidence(desk, case["id"])
    ruling = desk.row("SELECT * FROM case_rulings WHERE case_id=?", case["id"])
    disposition = [
        {"review": row["review"], "disposition": row["disposition"]}
        for row in desk.rows("SELECT review,disposition FROM case_reviews WHERE case_id=? ORDER BY review", case["id"])
    ]
    result = {key: case[key] for key in ("id", "status", "shop", "opened", "closed", "policy")}
    if actor.role != "seller":
        result.update(purpose=case["purpose"], evidence=evidence, digest=fingerprint(evidence))
    if ruling:
        result["ruling_digest"] = ruling["digest"]
    return {**result, "reviews": disposition}


def queue(desk, actor, _at, body):
    fields(body, ("shop",), ("state", "after", "limit"))
    merchant = desk.shop(body["shop"])
    shop = merchant["id"]
    actor.scope(shop)
    state = choice(body["state"], ("open", "ruled", "dismissed"), "案件状态") if "state" in body else None
    after = key(body["after"], "游标") if "after" in body else ""
    size = number(body.get("limit", 30), "页长", 1, 100)
    records = desk.rows("""
        SELECT c.id,c.shop,c.status,c.opened,c.closed,c.policy,COUNT(r.review) AS review_count
        FROM cases c JOIN case_reviews r ON r.case_id=c.id
        WHERE c.shop=? AND c.id>? AND (? IS NULL OR c.status=?)
        GROUP BY c.id ORDER BY c.id LIMIT ?
    """, shop, after, state, state, size + 1)
    return {"items": records[:size], "next": records[size-1]["id"] if len(records) > size else None}
