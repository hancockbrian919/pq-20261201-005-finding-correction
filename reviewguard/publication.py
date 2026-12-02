"""从权重变化生成有版本和可离线核对的评分发布件。"""
import json

from . import corrections, effects
from .contract import array, encode, fields, fingerprint, key, number, require, score, sha


def head(desk, shop):
    return desk.row("SELECT * FROM releases WHERE shop=? ORDER BY cursor DESC LIMIT 1", shop)


def last_event(desk, shop):
    return desk.scalar("SELECT MAX(seq) FROM score_events WHERE shop=?", shop) or 0


def _bound(desk, shop, cursor):
    if cursor:
        event = desk.find("SELECT shop FROM score_events WHERE seq=?", (cursor,), "评分游标")
        require(event["shop"] == shop, "scope", "评分游标不属于本商家")


def current(desk, actor, _at, body):
    fields(body, ("shop",))
    shop = desk.shop(body["shop"])["id"]
    actor.scope(shop)
    cursor = last_event(desk, shop)
    anchor = head(desk, shop)
    data = effects.projection(desk, shop, cursor)
    holds = corrections.open_holds(desk, shop)
    return {"shop": shop, "cursor": cursor, **data,
            "published": anchor["digest"] if anchor else None,
            "unpublished_changes": cursor > (anchor["cursor"] if anchor else 0),
            "correction_holds": holds, "paused": bool(holds)}


def issue(desk, actor, at, body):
    fields(body, ("id", "shop", "cursor", "previous"))
    id_value = key(body["id"], "发布编号")
    shop = desk.shop(body["shop"])
    actor.scope(shop["id"])
    actor.independent(shop["organization"])
    cursor = number(body["cursor"], "评分游标", 1)
    prior = sha(body["previous"], "前次发布摘要") if body["previous"] is not None else None
    _bound(desk, shop["id"], cursor)
    require(not corrections.open_holds(desk, shop["id"]),
            "state", "存在尚未重核收口的来源更正，暂停发布新评分")
    previous = desk.row("SELECT * FROM releases WHERE id=?", id_value)
    if previous:
        require((previous["shop"], previous["cursor"], previous["prior"]) == (shop["id"], cursor, prior),
                "conflict", "发布编号已经绑定其他承诺")
        return {"id": id_value, "digest": previous["digest"], "replayed": True}
    latest = head(desk, shop["id"])
    require(prior == (latest["digest"] if latest else None), "conflict", "前次发布已改变")
    require(cursor == last_event(desk, shop["id"]), "stale", "尚有新的评价处置，请查当前评分")
    require(latest is None or (cursor > latest["cursor"] and at >= latest["recorded"]),
            "conflict", "评分发布没有推进")
    require(at >= desk.scalar("SELECT MAX(recorded) FROM score_events WHERE shop=? AND seq<=?", shop["id"], cursor),
            "time", "发布早于评分事实")
    data = {
        "format": 1, "id": id_value, "shop": shop["id"], "previous": prior,
        "cursor": cursor, "recorded": at, "score": effects.projection(desk, shop["id"], cursor),
    }
    checksum = fingerprint(data)
    desk.change("INSERT INTO releases VALUES (?,?,?,?,?,?,?)", id_value, shop["id"], prior,
                cursor, at, checksum, encode(data))
    desk.event(actor, at, "publish-score", id_value, shop=shop["id"], cursor=cursor, digest=checksum)
    return {"id": id_value, "digest": checksum, "replayed": False}


def verify(body):
    fields(body, ("envelope", "expected"), ("shop",))
    envelope = fields(body["envelope"], ("publication", "digest"))
    data = fields(envelope["publication"], ("format", "id", "shop", "previous", "cursor", "recorded", "score"))
    number(data["format"], "格式", 1, 1)
    key(data["id"], "发布编号")
    shop = key(data["shop"], "商家")
    if "shop" in body:
        require(shop == key(body["shop"], "预期商家"), "scope", "发布件并非预期商家")
    if data["previous"] is not None:
        sha(data["previous"], "前次发布摘要")
    number(data["cursor"], "评分游标", 1)
    number(data["recorded"], "发布时点")
    aggregate = fields(data["score"], ("weighted", "weight", "revisions", "counted_reviews", "rating"))
    total = number(aggregate["weighted"], "加权评分总和")
    weight = number(aggregate["weight"], "权重合计")
    revisions = number(aggregate["revisions"], "变更数", 1, data["cursor"])
    count = number(aggregate["counted_reviews"], "计分评价数", 0, revisions)
    require(weight <= total <= 5*weight and bool(count) == bool(weight) and count <= weight,
            "integrity", "公开评分数值超出合法关系")
    require(aggregate["rating"] == score(total, weight), "integrity", "公开评分与加权事实不符")
    expected = sha(body["expected"], "独立获得的预期摘要")
    require(expected == sha(envelope["digest"], "发布件摘要") == fingerprint(data),
            "integrity", "发布件摘要与独立记录不符")
    return {"digest": expected, "shop": shop, "cursor": data["cursor"], "score": aggregate}


def _get(desk, actor, id_value):
    row = desk.find("SELECT * FROM releases WHERE id=?", (key(id_value, "发布编号"),), "发布件")
    actor.scope(row["shop"])
    return row


def export(desk, actor, _at, body):
    fields(body, ("id",))
    row = _get(desk, actor, body["id"])
    result = {"publication": json.loads(row["body"]), "digest": row["digest"]}
    verify({"envelope": result, "expected": row["digest"], "shop": row["shop"]})
    return result


def changes(desk, actor, _at, body):
    fields(body, ("prior", "next"), ("limit", "after"))
    former = _get(desk, actor, body["prior"])
    later = _get(desk, actor, body["next"])
    require(former["shop"] == later["shop"] and former["cursor"] < later["cursor"],
            "scope", "只能比较同一商家正序发布")
    limit = number(body.get("limit", 30), "页长", 1, 100)
    after = number(body.get("after", former["cursor"]), "游标", former["cursor"], later["cursor"])
    delta = desk.rows("""
        SELECT seq,review,before_weight,after_weight,stars,reason FROM score_events
        WHERE shop=? AND seq>? AND seq<=? ORDER BY seq LIMIT ?
    """, later["shop"], after, later["cursor"], limit+1)
    earlier_score = effects.projection(desk, former["shop"], former["cursor"])
    later_score = effects.projection(desk, later["shop"], later["cursor"])
    return {"prior": earlier_score, "later": later_score, "items": delta[:limit],
            "next": delta[limit-1]["seq"] if len(delta) > limit else None}


def history(desk, actor, _at, body):
    fields(body, ("shop",), ("after", "limit"))
    shop = desk.shop(body["shop"])["id"]
    actor.scope(shop)
    limit = number(body.get("limit", 30), "页长", 1, 100)
    after = number(body.get("after", 0), "游标")
    rows = desk.rows("SELECT id,cursor,recorded,digest,prior FROM releases WHERE shop=? AND cursor>? ORDER BY cursor LIMIT ?",
                     shop, after, limit+1)
    return {"shop": shop, "items": rows[:limit], "next": rows[limit-1]["cursor"] if len(rows) > limit else None}
