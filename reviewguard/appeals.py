"""独立核查对评分排除的申诉并更正实际贡献。"""
import json

from . import assess, cases, effects, rules
from .contract import choice, encode, fields, fingerprint, key, number, require, sha, text


def submit(desk, actor, at, body):
    fields(body, ("id", "case", "review", "reason"))
    id_value = key(body["id"], "申诉")
    case = cases.load(desk, actor, body["case"])
    review = assess._load(desk, actor, body["review"])
    reason = text(body["reason"], "申诉说明")
    source = desk.find("SELECT * FROM case_rulings WHERE case_id=?", (case["id"],), "原裁决")
    ruling = json.loads(source["body"])
    require(review["id"] in ruling and ruling[review["id"]]["action"] == "exclude", "decision", "该评价不属原排除决定")
    existing = desk.row("SELECT * FROM appeals WHERE id=?", id_value)
    if existing:
        require((existing["case_id"], existing["review"], existing["opened_by"], existing["reason"]) ==
                (case["id"], review["id"], actor.id, reason), "conflict", "申诉编号已绑定其他来件")
        return {"id": id_value, "state": existing["state"], "replayed": True}
    rule = rules.at_revision(desk, case["policy"])
    deadline = source["decided"] + rule["appeal_window"]
    require(source["decided"] <= at < deadline, "time", "申诉不在原裁决的可办理期限")
    require(not desk.scalar("SELECT 1 FROM appeals WHERE case_id=? AND review=?", case["id"], review["id"]),
            "conflict", "该评价已有申诉")
    desk.change("""
        INSERT INTO appeals(id,case_id,review,opened_by,opened,reason,state)
        VALUES (?,?,?,?,?,?,'pending')
    """, id_value, case["id"], review["id"], actor.id, at, reason)
    desk.event(actor, at, "submit-appeal", id_value, shop=case["shop"], case=case["id"])
    return {"id": id_value, "state": "pending", "deadline": deadline, "replayed": False}


def _load(desk, actor, id_value):
    record = desk.find("SELECT * FROM appeals WHERE id=?", (key(id_value, "申诉"),), "申诉")
    return record, cases.load(desk, actor, record["case_id"])


def decide(desk, actor, at, body):
    fields(body, ("id", "original", "action", "basis"))
    appeal, case = _load(desk, actor, body["id"])
    source = desk.find("SELECT * FROM case_rulings WHERE case_id=?", (case["id"],), "原裁决")
    for id_value in (case["opened_by"], source["decided_by"], appeal["opened_by"]):
        actor.independent(desk.member(id_value)["organization"])
    actor.independent(desk.shop(case["shop"])["organization"])
    require(sha(body["original"], "原裁决摘要") == source["digest"], "integrity", "申诉未引用实际原裁决")
    action = choice(body["action"], ("reinstate", "uphold"), "申诉决定")
    basis = text(body["basis"], "复核依据")
    if appeal["state"] == "decided":
        require((appeal["decision"], appeal["decided_by"], appeal["basis"]) == (action, actor.id, basis),
                "conflict", "申诉已有其他处理结果")
        return {"id": appeal["id"], "decision": action, "replayed": True}
    require(at >= appeal["opened"], "time", "复核不能早于申诉")
    assessment_id = None
    if action == "reinstate":
        review = assess._load(desk, actor, appeal["review"])
        policy = rules.latest(desk, at)
        assessment = assess.save(desk, review, policy, at)
        assessment_id = assessment["id"]
        effects.normal(desk, review, json.loads(assessment["evidence"]), policy, at)
    desk.change("UPDATE appeals SET state='decided',decision=?,decided_by=?,decided=?,basis=? WHERE id=?",
                action, actor.id, at, basis, appeal["id"])
    desk.event(actor, at, "decide-appeal", appeal["id"], decision=action,
               original=source["digest"], assessment=assessment_id)
    return {"id": appeal["id"], "decision": action, "replayed": False}


def show(desk, actor, _at, body):
    fields(body, ("id",))
    row, case = _load(desk, actor, body["id"])
    if actor.role == "seller":
        require(row["opened_by"] == actor.id, "permissions", "仅提供自己登记的申诉")
    keys = ("id", "case_id", "review", "opened", "state", "decision", "decided")
    result = {"shop": case["shop"], **{k: row[k] for k in keys}}
    if actor.role != "seller":
        result.update(reason=row["reason"], basis=row["basis"])
    return result


def page(desk, actor, _at, body):
    fields(body, ("shop",), ("limit", "after", "state"))
    shop = desk.shop(body["shop"])["id"]
    actor.scope(shop)
    state = choice(body["state"], ("pending", "decided"), "申诉状态") if "state" in body else None
    limit = number(body.get("limit", 30), "页长", 1, 100)
    after = key(body["after"], "申诉游标") if "after" in body else ""
    owner = actor.id if actor.role == "seller" else None
    rows = desk.rows("""
        SELECT a.id,a.case_id,a.review,a.opened,a.state,a.decision,a.decided
        FROM appeals a JOIN cases c ON c.id=a.case_id
        WHERE c.shop=? AND a.id>? AND (? IS NULL OR a.state=?) AND (? IS NULL OR a.opened_by=?)
        ORDER BY a.id LIMIT ?
    """, shop, after, state, state, owner, owner, limit+1)
    result = rows[:limit]
    return {"shop": shop, "items": result, "next": result[-1]["id"] if len(rows) > limit else None}
