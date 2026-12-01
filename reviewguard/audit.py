"""分页核验流水、评价事实和评分历史之间的一致性。"""
import json
from collections import defaultdict

from . import effects, publication
from .contract import array, fields, fingerprint, key, number, require, sha


def verify_segment(body):
    fields(body, ("after", "prior", "entries"))
    seq = number(body["after"], "流水起点")
    prior = sha(body["prior"], "流水前序")
    require(seq or prior == "0"*64, "integrity", "初始流水须从空前序开始")
    for item in array(body["entries"], "审计记录", 0, 1000):
        fields(item, ("seq", "prior", "record", "digest"))
        require(number(item["seq"], "流水号", 1) == seq + 1 and item["prior"] == prior,
                "integrity", "审计流水无法接续")
        record = fields(item["record"], ("at", "actor", "action", "subject", "detail"))
        key(record["actor"], "经办")
        key(record["action"], "动作")
        number(record["at"], "动作时点")
        require(isinstance(record["detail"], dict) and isinstance(record["subject"], str),
                "format", "审计记录字段不符")
        expected = fingerprint({"seq": item["seq"], "prior": prior, "record": record})
        require(expected == sha(item["digest"], "记录摘要"), "integrity", "审计记录被改动")
        seq, prior = item["seq"], expected
    return {"seq": seq, "digest": prior}


def _entries(desk, after, limit):
    return [{**row, "record": json.loads(row["record"])} for row in desk.rows(
        "SELECT * FROM journal WHERE seq>? ORDER BY seq LIMIT ?", after, limit)]


def segment(desk, actor, _at, body):
    fields(body, (), ("after", "limit"))
    require(actor.shop is None, "scope", "全局流水需要全局审计权限")
    after = number(body.get("after", 0), "流水游标")
    limit = number(body.get("limit", 100), "页长", 1, 1000)
    prior = desk.find("SELECT digest FROM journal WHERE seq=?", (after,), "前序流水")["digest"] if after else "0"*64
    fetched = _entries(desk, after, limit+1)
    payload = {"after": after, "prior": prior, "entries": fetched[:limit]}
    end = verify_segment(payload)
    return {"segment": payload, "end": end, "next": end["seq"] if len(fetched) > limit else None}


def _journal(desk):
    seq, prior = 0, "0"*64
    while True:
        delta = _entries(desk, seq, 500)
        if not delta:
            return {"seq": seq, "digest": prior}
        mark = verify_segment({"after": seq, "prior": prior, "entries": delta})
        seq, prior = mark["seq"], mark["digest"]


def _effects(desk, shop):
    histories = defaultdict(list)
    for event in desk.rows("SELECT * FROM score_events WHERE shop=? ORDER BY seq", shop):
        histories[event["review"]].append(event)
    subjects = desk.rows("""
        SELECT r.id,r.stars,r.fingerprint,e.version,e.weight,e.reason,e.changed,e.policy
        FROM reviews r LEFT JOIN effects e ON e.review=r.id WHERE r.shop=? ORDER BY r.id
    """, shop)
    issues = []
    for row in subjects:
        weight = 0
        version = 0
        time = 0
        reason = None
        policy = None
        for event in histories.pop(row["id"], []):
            valid = (event["before_weight"] == weight and event["stars"] == row["stars"]
                     and event["version"] == version+1 and 0 <= event["after_weight"] <= 100
                     and event["recorded"] >= time)
            if not valid:
                issues.append({"kind": "score-event", "review": row["id"], "seq": event["seq"]})
            weight, version, time, reason = event["after_weight"], event["version"], event["recorded"], event["reason"]
            policy = event["policy"]
        if not version or (version, weight, time, reason, policy) != (row["version"], row["weight"], row["changed"], row["reason"], row["policy"]):
            issues.append({"kind": "score-effect", "review": row["id"]})
    issues.extend({"kind": "wrong-event-scope", "review": key} for key in sorted(histories))
    return issues, len(subjects)


def _publications(desk, shop):
    prior = None
    time = 0
    issues = []
    rows = desk.rows("SELECT * FROM releases WHERE shop=? ORDER BY cursor", shop)
    for row in rows:
        try:
            data = json.loads(row["body"])
            artifact = {"publication": data, "digest": row["digest"]}
            publication.verify({"envelope": artifact, "expected": row["digest"], "shop": shop})
            require(data["previous"] == row["prior"] == prior and data["cursor"] == row["cursor"]
                    and data["recorded"] == row["recorded"] >= time and data["id"] == row["id"],
                    "integrity", "发布件前序或索引不匹配")
            require(data["score"] == effects.projection(desk, shop, row["cursor"]),
                    "integrity", "原评分游标不能复算发布件")
        except ValueError:
            issues.append({"kind": "publication", "release": row["id"]})
        prior = row["digest"]
        time = row["recorded"]
    return issues, len(rows)


def verify_shop(desk, actor, _at, body):
    fields(body, ("shop",))
    shop = desk.shop(body["shop"])["id"]
    actor.scope(shop)
    effects_issues, review_count = _effects(desk, shop)
    release_issues, release_count = _publications(desk, shop)
    integrity = desk.scalar("PRAGMA quick_check")
    links = len(desk.rows("PRAGMA foreign_key_check"))
    return {
        "shop": shop, "valid": integrity == "ok" and not links and not effects_issues and not release_issues,
        "review_count": review_count, "release_count": release_count,
        "storage": integrity, "foreign_key_errors": links,
        "issues": effects_issues + release_issues,
        "journal": _journal(desk) if actor.shop is None else None,
    }


def review_basis(desk, actor, _at, body):
    fields(body, ("review",))
    review = desk.find("SELECT * FROM reviews WHERE id=?", (key(body["review"], "评价"),), "评价")
    actor.scope(review["shop"])
    payload = {key: review[key] for key in ("id","shop","delivery","customer","service","stars","comment","observed")}
    require(fingerprint(payload) == review["fingerprint"], "integrity", "原始来件摘要和存档不匹配")
    scans = desk.rows("SELECT * FROM assessments WHERE review=? ORDER BY id", review["id"])
    for row in scans:
        decoded = json.loads(row["evidence"])
        require(fingerprint(decoded) == row["digest"] and decoded["review"] == review["id"]
                and decoded["policy"] == row["policy"], "integrity", "检测摘要与索引不匹配")
    decisions = desk.rows("""
        SELECT r.case_id,r.disposition,c.digest FROM case_reviews r
        JOIN case_rulings c ON c.case_id=r.case_id WHERE r.review=? ORDER BY c.decided
    """, review["id"])
    appeals = desk.rows("SELECT id,case_id,state,decision FROM appeals WHERE review=? ORDER BY id", review["id"])
    return {"review": review["id"], "digest": review["fingerprint"],
            "assessment_digests": [row["digest"] for row in scans], "rulings": decisions, "appeals": appeals}
