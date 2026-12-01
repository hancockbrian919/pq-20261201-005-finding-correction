"""复核规则调整的评分影响，在证据未变化时按核准范围落实。"""
import json

from . import assess, effects, publication, rules
from .contract import encode, fields, fingerprint, key, keys, number, require, sha


def _shop(desk, actor, raw):
    shop = desk.shop(raw)
    actor.scope(shop["id"])
    actor.independent(shop["organization"])
    return shop["id"]


def _select(desk, actor, shop, explicit, at):
    if explicit is not None:
        rows = [assess._load(desk, actor, item) for item in explicit]
        require(all(row["shop"] == shop for row in rows), "scope", "重核范围应局限于本商家")
        require(all(row["recorded"] <= at for row in rows), "time", "重核不能早于评价收件")
        return rows
    rows = desk.rows("SELECT * FROM reviews WHERE shop=? AND recorded<=? ORDER BY id LIMIT 501", shop, at)
    require(0 < len(rows) <= 500, "limit", "重核范围为空或过大，请指定待重核评价")
    return rows


def _proposal(desk, actor, at, shop, subset):
    policy = rules.latest(desk, at)
    rows = _select(desk, actor, shop, subset, at)
    updates = []
    for row in rows:
        impact = desk.find("SELECT * FROM effects WHERE review=?", (row["id"],), "计分影响")
        require(impact["changed"] <= at, "time", "重核计划早于评分变动")
        current = assess.evaluate(desk, row, policy, at)
        if impact["reason"] == "case-excluded":
            weight = 0
            reason = impact["reason"]
        elif current["purchase"] == "verified":
            weight = policy["proof_weight"]
            reason = "purchase-verified"
        else:
            weight = policy["unverified_weight"]
            reason = "purchase-unverified"
        updates.append({
            "review": row["id"], "before": impact["weight"], "after": weight,
            "version": impact["version"], "stars": row["stars"],
            "reason_before": impact["reason"], "reason_after": reason, "evidence": fingerprint(current),
        })
    return {
        "policy": policy["revision"], "policy_digest": fingerprint(policy),
        "shop": shop, "subset": subset, "checks": updates, "cursor": publication.last_event(desk, shop),
        "weight_change": sum(row["after"] - row["before"] for row in updates),
        "score_change": sum((row["after"] - row["before"]) * row["stars"] for row in updates),
    }


def preview(desk, actor, at, body):
    fields(body, ("shop",), ("reviews",))
    shop = _shop(desk, actor, body["shop"])
    ids = keys(body["reviews"], "重核范围", 1) if "reviews" in body else None
    result = _proposal(desk, actor, at, shop, ids)
    return {**result, "digest": fingerprint(result)}


def request(desk, actor, at, body):
    fields(body, ("id", "shop", "expected"), ("reviews",))
    id_value = key(body["id"], "重核计划")
    selected = {name: body[name] for name in ("reviews", "shop") if name in body}
    result = preview(desk, actor, at, selected)
    require(sha(body["expected"], "预检摘要") == result["digest"], "stale", "重核依据已变化")
    before = desk.row("SELECT * FROM reweights WHERE id=?", id_value)
    if before:
        require(before["digest"] == result["digest"] and before["actor"] == actor.id,
                "conflict", "计划编号已用于其他事实")
        return {"id": id_value, "state": before["state"], "digest": before["digest"], "replayed": True}
    require(any(row["before"] != row["after"] or row["reason_before"] != row["reason_after"]
                for row in result["checks"]), "decision", "没有可应用的评分变化")
    stamp = result.pop("digest")
    desk.change("INSERT INTO reweights VALUES (?,?,?,?,?,?,?,NULL,'requested',NULL)",
                id_value, result["shop"], result["policy"], at, actor.id, encode(result), stamp)
    desk.event(actor, at, "request-reweight", id_value, shop=result["shop"], digest=stamp)
    return {"id": id_value, "state": "requested", "digest": stamp, "replayed": False}


def _load(desk, actor, raw):
    row = desk.find("SELECT * FROM reweights WHERE id=?", (key(raw, "重核计划"),), "重核计划")
    _shop(desk, actor, row["shop"])
    return row


def commit(desk, actor, at, body):
    fields(body, ("id", "expected"))
    plan = _load(desk, actor, body["id"])
    require(sha(body["expected"], "计划摘要") == plan["digest"], "conflict", "重核计划摘要不符")
    if plan["state"] == "applied":
        require(plan["applied_by"] == actor.id, "conflict", "计划已由另一位经办完成")
        return {"id": plan["id"], "state": "applied", "replayed": True}
    require(plan["state"] == "requested" and at >= plan["requested"], "state", "该重核计划不能落实")
    actor.independent(desk.member(plan["actor"])["organization"])
    previous = json.loads(plan["body"])
    require(fingerprint(previous) == plan["digest"], "integrity", "存档计划内容不符")
    current = _proposal(desk, actor, at, plan["shop"], previous["subset"])
    require(fingerprint(current) == plan["digest"], "stale", "计划生成后评分、证据或规则已变化")
    policy = rules.at_revision(desk, plan["policy"])
    for item in current["checks"]:
        review = assess._load(desk, actor, item["review"])
        assess.save(desk, review, policy, at)
        effects.apply(desk, review, at, item["after"], item["reason_after"], plan["policy"])
    desk.change("UPDATE reweights SET state='applied',completed=?,applied_by=? WHERE id=?", at, actor.id, plan["id"])
    desk.event(actor, at, "commit-reweight", plan["id"], shop=plan["shop"], delta=current["weight_change"])
    return {"id": plan["id"], "state": "applied", "replayed": False}


def cancel(desk, actor, at, body):
    fields(body, ("id", "expected"))
    plan = _load(desk, actor, body["id"])
    require(actor.id == plan["actor"], "permissions", "只允许原申请人终止尚未应用的计划")
    require(sha(body["expected"], "计划摘要") == plan["digest"], "conflict", "计划摘要不一致")
    require(plan["state"] == "requested" and at >= plan["requested"], "state", "计划不能终止")
    desk.change("UPDATE reweights SET state='cancelled',completed=? WHERE id=?", at, plan["id"])
    desk.event(actor, at, "cancel-reweight", plan["id"], shop=plan["shop"])
    return {"id": plan["id"], "state": "cancelled"}


def show(desk, actor, _at, body):
    fields(body, ("id",))
    row = _load(desk, actor, body["id"])
    data = json.loads(row["body"])
    require(fingerprint(data) == row["digest"], "integrity", "重核计划记录被修改")
    return {**{name: row[name] for name in ("id", "actor", "requested", "completed", "state", "digest")}, "plan": data}


def page(desk, actor, _at, body):
    fields(body, ("shop",), ("after", "limit"))
    shop = _shop(desk, actor, body["shop"])
    after = key(body["after"], "计划游标") if "after" in body else ""
    limit = number(body.get("limit", 30), "页长", 1, 100)
    results = desk.rows("""
        SELECT id,policy,requested,completed,state,digest FROM reweights
        WHERE shop=? AND id>? ORDER BY id LIMIT ?
    """, shop, after, limit+1)
    return {"shop": shop, "items": results[:limit],
            "after": results[limit-1]["id"] if len(results)>limit else None}
