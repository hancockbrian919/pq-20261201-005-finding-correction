"""导入受控来源的离线来件，校验批次连续性和实际转交范围。"""
import hashlib
import hmac
import json
import os
import stat
from pathlib import Path

from . import intake
from .contract import array, choice, encode, fields, fingerprint, key, number, require, sha


KINDS = ("review", "delivery")


def _file_path(root, name, edition):
    return Path(root) / "secrets" / f"{name}.{edition}"


def _stored_key(path, *, setup=None):
    if setup is not None:
        parent = path.parent
        parent.mkdir(mode=0o700, exist_ok=True)
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_mode & 0o077 == 0,
                "storage", "来源凭据目录应为私有普通目录")
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(handle, "w", encoding="ascii") as stream:
            stream.write(setup)
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077, "storage", "来源凭据应为私有普通文件")
    with path.open("r", encoding="ascii") as stream:
        return bytes.fromhex(sha(stream.read(65), "来源凭据"))


def _key_hash(secret):
    return hashlib.sha256(secret).hexdigest()


def make_key(root, body):
    fields(body, ("stream", "edition"))
    name = key(body["stream"], "来源流")
    edition = number(body["edition"], "凭据代", 1)
    require(Path(root).is_dir(), "storage", "尚未初始化私有工作目录")
    secret = os.urandom(32)
    result = _stored_key(_file_path(root, name, edition), setup=secret.hex())
    return {"stream": name, "edition": edition, "commitment": _key_hash(result)}


def _stream(desk, name):
    return desk.find("SELECT * FROM source_streams WHERE id=?", (key(name, "来源流"),), "来源流")


def _owner(desk, actor, stream):
    actor.scope(stream["shop"])
    require(actor.id == stream["owner"] or actor.role in {"admin", "auditor"},
            "permissions", "该经办不属于此来源流")


def register(desk, actor, at, body):
    fields(body, ("id", "owner", "kind", "shop", "commitment"))
    name = key(body["id"], "来源流")
    member = desk.member(body["owner"])
    require(member["active"] and member["role"] == "intake", "permissions", "来源须由已登记的来件经办负责")
    kind = choice(body["kind"], KINDS, "来源职责")
    shop = body["shop"]
    if shop is not None:
        owner = desk.shop(shop)
        require(owner["organization"] != member["organization"], "independence", "来源组织须独立于商家")
    require(member["shop"] is None or member["shop"] == shop, "scope", "经办不能登记本范围外的来源")
    commitment = sha(body["commitment"], "凭据承诺")
    require(not desk.scalar("SELECT 1 FROM source_streams WHERE id=?", name), "duplicate", "来源编号已登记")
    desk.change("INSERT INTO source_streams VALUES (?,?,?,?,?,NULL)", name, member["id"], shop, kind, at)
    desk.change("INSERT INTO source_versions VALUES (?,1,1,?,?)", name, at, commitment)
    desk.event(actor, at, "register-stream", name, shop=shop, kind=kind, commitment=commitment)
    return {"id": name, "edition": 1, "first_sequence": 1}


def close(desk, actor, at, body):
    fields(body, ("id",))
    row = _stream(desk, body["id"])
    require(row["closed"] is None and row["created"] <= at, "state", "来源流不能关闭")
    head = _head(desk, row["id"])
    require(head is None or head["received"] <= at, "time", "关闭不得早于最新来件")
    desk.change("UPDATE source_streams SET closed=? WHERE id=?", at, row["id"])
    desk.event(actor, at, "close-stream", row["id"])
    return {"id": row["id"], "closed": at}


def _head(desk, stream):
    return desk.row("SELECT seq,digest,received FROM source_imports WHERE stream=? ORDER BY seq DESC LIMIT 1", stream)


def rotate(desk, actor, at, body):
    fields(body, ("id", "edition", "sequence_from", "commitment"))
    stream = _stream(desk, body["id"])
    require(stream["closed"] is None and at >= stream["created"], "state", "已关闭的来源不能更换凭据")
    edition = number(body["edition"], "凭据代", 2)
    seq = number(body["sequence_from"], "开始序号", 1)
    commitment = sha(body["commitment"], "凭据承诺")
    latest = desk.row("SELECT * FROM source_versions WHERE stream=? ORDER BY edition DESC LIMIT 1", stream["id"])
    head = _head(desk, stream["id"])
    require(edition == latest["edition"] + 1 and seq == (head["seq"] + 1 if head else 1)
            and seq > latest["sequence_from"], "conflict", "已实收批次确定凭据交接边界")
    require(at >= latest["installed"] and (head is None or at >= head["received"]), "time", "凭据更新不能倒退")
    require(not desk.scalar("SELECT 1 FROM source_versions WHERE stream=? AND key_digest=?",
                            stream["id"], commitment), "conflict", "旧凭据不可用作新凭据")
    desk.change("INSERT INTO source_versions VALUES (?,?,?,?,?)", stream["id"], edition, seq, at, commitment)
    desk.event(actor, at, "rotate-stream", stream["id"], edition=edition, sequence_from=seq)
    return {"id": stream["id"], "edition": edition, "first_sequence": seq}


def _manifest(body):
    fields(body, ("stream", "edition", "sequence", "previous", "occasion", "items"))
    seq = number(body["sequence"], "来件序号", 1)
    if seq == 1:
        require(body["previous"] is None, "format", "来源首批不应提供前序")
    else:
        sha(body["previous"], "前序摘要")
    items = array(body["items"], "来件事实", 1, 200)
    require(all(isinstance(item, dict) for item in items), "format", "来件项应为对象")
    return {
        "stream": key(body["stream"], "来源流"),
        "edition": number(body["edition"], "凭据代", 1),
        "sequence": seq, "previous": body["previous"],
        "occasion": number(body["occasion"], "来源记录时刻"),
        "items": items,
    }


def _stamp(secret, body):
    payload = ("reviewguard-source-v1\n" + encode(body)).encode("utf-8")
    return hmac.new(secret, payload, "sha256").hexdigest()


def seal(root, body):
    data = _manifest(body)
    secret = _stored_key(_file_path(root, data["stream"], data["edition"]))
    return {"manifest": data, "auth": _stamp(secret, data)}


def _materialize(desk, actor, at, stream, data):
    items = data["items"]
    ids = [key(item.get("id"), "来件事实") for item in items]
    require(len(set(ids)) == len(ids), "duplicate", "批次中有重复事实")
    kind = stream["kind"]
    table, column, name = (
        ("source_reviews", "review", "observed") if kind == "review"
        else ("source_deliveries", "delivery", "completed")
    )
    for item in items:
        require(number(item.get(name), "事实时点") <= data["occasion"], "time", "批次不能覆盖其后发生的事实")
        require(stream["shop"] is None or item.get("shop") == stream["shop"], "scope", "来件超出来源流商家范围")
        require(not desk.scalar(f"SELECT 1 FROM {table} WHERE {column}=?", item["id"]),
                "conflict", "此事实已在其他认证批次登记")
    if kind == "review":
        tag = "auth-" + fingerprint({"stream": data["stream"], "seq": data["sequence"]})[:48]
        processed = intake.receive_batch(desk, actor, at, {"reviews": items, "id": tag})["items"]
    else:
        processed = [intake.delivery(desk, actor, at, item) for item in items]
    require(not any(row["replayed"] for row in processed), "conflict", "已有事实不能补贴认证来源")
    return table, processed


def receive(desk, actor, at, body):
    fields(body, ("manifest", "auth"))
    data = _manifest(body["manifest"])
    name, edition, seq = data["stream"], data["edition"], data["sequence"]
    stream = _stream(desk, name)
    _owner(desk, actor, stream)
    require(actor.id == stream["owner"], "permissions", "认证来件须由登记负责人接收")
    version = desk.find("SELECT * FROM source_versions WHERE stream=? AND sequence_from<=? ORDER BY edition DESC LIMIT 1",
                        (name, seq), "适用凭据")
    require(edition == version["edition"], "integrity", "凭据对本序号无效")
    secret = _stored_key(_file_path(desk.root, name, edition))
    require(hmac.compare_digest(_key_hash(secret), version["key_digest"]), "integrity", "本地凭据承诺不符")
    token = sha(body["auth"], "认证摘要")
    require(hmac.compare_digest(_stamp(secret, data), token), "integrity", "来源认证未通过")
    checksum = fingerprint({"manifest": data, "auth": token})
    old = desk.row("SELECT digest,result FROM source_imports WHERE stream=? AND seq=?", name, seq)
    if old:
        require(old["digest"] == checksum, "conflict", "相同来源序号不能使用不同内容")
        return {**json.loads(old["result"]), "replayed": True}
    require(stream["closed"] is None, "state", "来源已关闭")
    require(stream["created"] <= at and version["installed"] <= at and data["occasion"] <= at,
            "time", "来源、凭据或来件时点不符")
    head = _head(desk, name)
    require((seq, data["previous"]) == ((head["seq"] + 1, head["digest"]) if head else (1, None)),
            "conflict", "来件序号或前序摘要不连续")
    require(head is None or at >= head["received"], "time", "收件时点不能倒退")
    table, processed = _materialize(desk, actor, at, stream, data)
    result = {"stream": name, "sequence": seq, "digest": checksum, "items": processed}
    desk.change("INSERT INTO source_imports VALUES (?,?,?,?,?,?,?,?,?)",
                name, seq, edition, data["previous"], checksum, at, data["occasion"],
                encode({"manifest": data, "auth": token}), encode(result))
    for item in processed:
        desk.change(f"INSERT INTO {table} VALUES (?,?,?)", name, seq, item["id"])
    desk.event(actor, at, "receive-source", name, sequence=seq, digest=checksum, count=len(processed))
    return {**result, "replayed": False}


def show(desk, actor, _at, body):
    fields(body, ("id",), ("after", "limit"))
    row = _stream(desk, body["id"])
    _owner(desk, actor, row)
    after = number(body.get("after", 0), "来源游标")
    limit = number(body.get("limit", 20), "页长", 1, 100)
    history = desk.rows("""
        SELECT seq,edition,digest,prior,received,occasion
        FROM source_imports WHERE stream=? AND seq>? ORDER BY seq LIMIT ?
    """, row["id"], after, limit+1)
    editions = desk.rows("SELECT edition,sequence_from,installed FROM source_versions WHERE stream=? ORDER BY edition",
                         row["id"])
    return {"stream": row, "editions": editions, "imports": history[:limit],
            "after": history[limit-1]["seq"] if len(history) > limit else None}


def _verify_import(desk, stream, item, prefix, expected_sequence):
    envelope = fields(json.loads(item["body"]), ("manifest", "auth"))
    manifest = _manifest(envelope["manifest"])
    require(fingerprint(envelope) == item["digest"] and item["seq"] == expected_sequence
            and item["prior"] == manifest["previous"] == prefix
            and (manifest["stream"], manifest["edition"], manifest["sequence"], manifest["occasion"])
            == (stream["id"], item["edition"], item["seq"], item["occasion"]),
            "integrity", "认证来件索引或序列不符")
    require(item["occasion"] <= item["received"], "integrity", "归档时刻晚于实际接收")
    version = desk.find(
        "SELECT * FROM source_versions WHERE stream=? AND sequence_from<=? ORDER BY edition DESC LIMIT 1",
        (stream["id"], item["seq"]), "历史凭据",
    )
    require(version["edition"] == item["edition"] and version["installed"] <= item["received"],
            "integrity", "历史来件的凭据代超出适用范围")
    secret = _stored_key(_file_path(desk.root, stream["id"], item["edition"]))
    require(hmac.compare_digest(_key_hash(secret), version["key_digest"])
            and hmac.compare_digest(_stamp(secret, manifest), sha(envelope["auth"], "认证摘要")),
            "integrity", "历史来件不再匹配独立认证依据")
    normalized = {value["id"]: value for value in manifest["items"]}
    result = json.loads(item["result"])
    require((result["stream"], result["sequence"], result["digest"]) ==
            (stream["id"], item["seq"], item["digest"]), "integrity", "收据标注的范围不符")
    expected = sorted(normalized)
    require(len(expected) == len(manifest["items"]) and expected == sorted(value["id"] for value in result["items"]),
            "integrity", "认证来件与实收事实不一致")
    if stream["kind"] == "review":
        actual = desk.rows("""
            SELECT q.* FROM source_reviews r JOIN reviews q ON q.id=r.review
            WHERE r.stream=? AND r.seq=? ORDER BY q.id
        """, stream["id"], item["seq"])
        for row in actual:
            original = intake._normalize_review(normalized[row["id"]], item["occasion"])
            require(row["recorded"] == item["received"] and row["origin"] == stream["owner"]
                    and fingerprint(original) == row["fingerprint"]
                    and all(row[name] == value for name, value in original.items()),
                    "integrity", "实收评价的内容与源件不一致")
    else:
        actual = desk.rows("""
            SELECT d.* FROM source_deliveries n JOIN deliveries d ON d.id=n.delivery
            WHERE n.stream=? AND n.seq=? ORDER BY d.id
        """, stream["id"], item["seq"])
        for row in actual:
            original = normalized[row["id"]]
            require(row["recorded"] == item["received"] and row["source"] == stream["owner"]
                    and all(row[name] == original[name] for name in ("shop","customer","service","completed")),
                    "integrity", "实收履约凭据的内容与源件不一致")
    require(expected == [ref["id"] for ref in actual], "integrity", "认证事实缺少实际归属")


def verify(desk, actor, _at, body):
    fields(body, ("id",), ("after", "limit"))
    row = _stream(desk, body["id"])
    _owner(desk, actor, row)
    after = number(body.get("after", 0), "来源游标")
    limit = number(body.get("limit", 50), "页长", 1, 100)
    prefix = (desk.find("SELECT digest FROM source_imports WHERE stream=? AND seq=?",
                        (row["id"], after), "来源前序")["digest"] if after else None)
    records = desk.rows("SELECT * FROM source_imports WHERE stream=? AND seq>? ORDER BY seq LIMIT ?",
                        row["id"], after, limit+1)
    errors = []
    for item in records[:limit]:
        try:
            _verify_import(desk, row, item, prefix, after+1)
        except (KeyError, ValueError, OSError, TypeError) as error:
            errors.append({"sequence": item["seq"], "reason": str(error)})
        after, prefix = item["seq"], item["digest"]
    return {"stream": row["id"], "valid": not errors, "errors": errors,
            "last_sequence": after, "digest": prefix, "next": after if len(records)>limit else None}
