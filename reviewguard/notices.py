"""按实际发布的评分变化生成商家可核对的处置通知。"""
import json

from . import effects, publication
from .contract import array, encode, fields, fingerprint, key, number, require, sha


def _aggregate(desk, shop, lower, upper):
    rows = desk.rows("""
        SELECT reason,COUNT(*) AS changes,SUM(after_weight-before_weight) AS difference,
               SUM((after_weight-before_weight)*stars) AS score_difference
        FROM score_events WHERE shop=? AND seq>? AND seq<=? GROUP BY reason ORDER BY reason
    """, shop, lower, upper)
    result = [dict(row) for row in rows]
    require(result, "decision", "没有可告知的评分事实")
    return result


def _compose(desk, current, former):
    shop = current["shop"]
    old_cursor = former["cursor"] if former else 0
    new_cursor = current["cursor"]
    former_score = effects.projection(desk, shop, old_cursor)
    next_score = effects.projection(desk, shop, new_cursor)
    return {
        "shop": shop,
        "publication": current["id"], "publication_digest": current["digest"],
        "previous": former["id"] if former else None,
        "previous_digest": former["digest"] if former else None,
        "before": {k: former_score[k] for k in ("counted_reviews", "weight", "weighted", "rating")},
        "after": {k: next_score[k] for k in ("counted_reviews", "weight", "weighted", "rating")},
        "causes": _aggregate(desk, shop, old_cursor, new_cursor),
    }


def issue(desk, actor, at, body):
    fields(body, ("id", "publication", "expected"))
    id_value = key(body["id"], "通知")
    current = publication._get(desk, actor, body["publication"])
    actor.independent(desk.shop(current["shop"])["organization"])
    require(at >= current["recorded"], "time", "发通知不能早于原发布")
    require(sha(body["expected"], "发布摘要") == current["digest"], "integrity", "通知没有引用实际的发布")
    former = desk.find("SELECT * FROM releases WHERE digest=?", (current["prior"],), "前次发布") if current["prior"] else None
    data = _compose(desk, current, former)
    checksum = fingerprint(data)
    before = desk.row("SELECT * FROM notices WHERE id=?", id_value)
    if before:
        require(before["digest"] == checksum and before["actor"] == actor.id, "conflict", "通知编号已被绑定")
        return {"id": id_value, "digest": checksum, "replayed": True}
    require(not desk.scalar("SELECT 1 FROM notices WHERE shop=? AND release=?", current["shop"], current["id"]),
            "conflict", "该发布件已有通知")
    desk.change("INSERT INTO notices VALUES (?,?,?,?,?,?,?,?)", id_value, current["shop"], current["id"],
                former["id"] if former else None, at, actor.id, checksum, encode(data))
    desk.event(actor, at, "issue-notice", id_value, shop=current["shop"], digest=checksum)
    return {"id": id_value, "digest": checksum, "replayed": False}


def _load(desk, actor, id_value):
    data = desk.find("SELECT * FROM notices WHERE id=?", (key(id_value, "通知"),), "通知")
    actor.scope(data["shop"])
    return data


def acknowledge(desk, actor, at, body):
    fields(body, ("id", "digest"))
    notice = _load(desk, actor, body["id"])
    require(actor.shop == notice["shop"] and actor.organization == desk.shop(notice["shop"])["organization"],
            "scope", "通知须由对应商家经办确认接收")
    require(sha(body["digest"], "通知摘要") == notice["digest"], "integrity", "通知不是实际交付版本")
    require(at >= notice["made"], "time", "确认接收不应早于发送")
    require(fingerprint(json.loads(notice["body"])) == notice["digest"], "integrity", "通知档案与摘要不符")
    previous = desk.scalar("SELECT at FROM acknowledgments WHERE notice=? AND recipient=?", notice["id"], actor.id)
    if previous is not None:
        return {"id": notice["id"], "at": previous, "replayed": True}
    desk.change("INSERT INTO acknowledgments VALUES (?,?,?)", notice["id"], actor.id, at)
    desk.event(actor, at, "ack-notice", notice["id"], shop=notice["shop"])
    return {"id": notice["id"], "at": at, "replayed": False}


def read(desk, actor, _at, body):
    fields(body, ("id",))
    row = _load(desk, actor, body["id"])
    document = json.loads(row["body"])
    require(fingerprint(document) == row["digest"], "integrity", "历史通知摘要不一致")
    known = desk.scalar("SELECT at FROM acknowledgments WHERE notice=? AND recipient=?", row["id"], actor.id)
    result = {"id": row["id"], "digest": row["digest"], "made": row["made"], "notice": document, "received": known}
    if actor.role == "auditor":
        result["acknowledgments"] = desk.rows("""
            SELECT recipient,at FROM acknowledgments WHERE notice=? ORDER BY at,recipient
        """, row["id"])
    return result


def page(desk, actor, _at, body):
    fields(body, ("shop",), ("after", "limit"))
    shop = desk.shop(body["shop"])["id"]
    actor.scope(shop)
    after = key(body["after"], "通知游标") if "after" in body else ""
    limit = number(body.get("limit", 30), "页长", 1, 100)
    records = desk.rows("""
        SELECT n.id,n.shop,n.release,n.digest,n.made,a.at AS received
        FROM notices n LEFT JOIN acknowledgments a ON a.notice=n.id AND a.recipient=?
        WHERE n.shop=? AND n.id>? ORDER BY n.id LIMIT ?
    """, actor.id, shop, after, limit+1)
    return {"items": records[:limit], "next": records[limit-1]["id"] if len(records)>limit else None}


def verify(body):
    fields(body, ("notice", "expected"))
    data = fields(body["notice"], ("shop", "publication", "publication_digest", "previous",
                                    "previous_digest", "before", "after", "causes"))
    key(data["shop"], "商家")
    key(data["publication"], "发行件")
    sha(data["publication_digest"], "发布摘要")
    if data["previous"] is not None:
        key(data["previous"], "前次发布")
        sha(data["previous_digest"], "前次发布摘要")
    else:
        require(data["previous_digest"] is None, "format", "首次通知不应有前次摘要")
    before = fields(data["before"], ("counted_reviews", "weight", "weighted", "rating"))
    after = fields(data["after"], ("counted_reviews", "weight", "weighted", "rating"))
    for report in (before, after):
        number(report["counted_reviews"], "计分条数")
        number(report["weight"], "合计权重")
        number(report["weighted"], "加权总分")
    weight = 0
    points = 0
    for row in array(data["causes"], "变动类别", 1, 100):
        fields(row, ("reason", "changes", "difference", "score_difference"))
        key(row["reason"], "变动缘由")
        number(row["changes"], "本类变动", lower=1)
        weight += number(row["difference"], "权重变化", -(2**53-1))
        points += number(row["score_difference"], "分值变化", -(2**53-1))
    require(before["weight"] + weight == after["weight"] and before["weighted"] + points == after["weighted"],
            "integrity", "通知所列实际变化无法解释评分")
    expected = sha(body["expected"], "通知摘要")
    require(fingerprint(data) == expected, "integrity", "通知摘要不符合独立记录")
    return {"valid": True, "digest": expected, "publication": data["publication"], "shop": data["shop"]}
