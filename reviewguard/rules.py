"""版本化管理评价证据和评分的审查口径。"""
import json

from .contract import encode, fields, fingerprint, key, number, require


DEFAULT = {
    "revision": 1, "purchase_window": 86400 * 7, "proof_weight": 4,
    "unverified_weight": 1, "cohort_window": 3600, "cohort_minimum": 3,
    "appeal_window": 86400 * 14, "max_case_reviews": 100,
}


def normalize(body):
    fields(body, DEFAULT.keys())
    return {
        "revision": number(body["revision"], "规则版次", 1),
        "purchase_window": number(body["purchase_window"], "消费后可提交时限", 60, 90 * 86400),
        "proof_weight": number(body["proof_weight"], "已核评价权重", 1, 100),
        "unverified_weight": number(body["unverified_weight"], "未核评价权重", 0, 100),
        "cohort_window": number(body["cohort_window"], "复核观测窗口", 60, 86400),
        "cohort_minimum": number(body["cohort_minimum"], "复核最少相似证据数", 2, 100),
        "appeal_window": number(body["appeal_window"], "申诉期限", 3600, 90 * 86400),
        "max_case_reviews": number(body["max_case_reviews"], "单案复核对象限制", 1, 500),
    }


def install(desk, actor, at, body):
    data = normalize(body)
    require(data["unverified_weight"] <= data["proof_weight"], "policy", "未核评价不能高于凭据已核评价")
    rev = data["revision"]
    existing = desk.row("SELECT * FROM policies WHERE revision=?", rev)
    if existing:
        require(existing["body"] == encode(data), "conflict", "不能替换已使用的规则版次")
        return {"revision": rev, "digest": fingerprint(data), "replayed": True}
    current = desk.row("SELECT * FROM policies ORDER BY revision DESC LIMIT 1")
    require(rev == (current["revision"] + 1 if current else 1), "policy", "规则版次应逐次追加")
    require(current is None or at >= current["installed"], "time", "规则时点不能倒退")
    desk.change("INSERT INTO policies VALUES (?,?,?)", rev, encode(data), at)
    desk.event(actor, at, "install-policy", str(rev))
    return {"revision": rev, "digest": fingerprint(data), "replayed": False}


def latest(desk, at):
    row = desk.find("SELECT body FROM policies WHERE installed<=? ORDER BY revision DESC LIMIT 1",
                    (at,), "当前规则")
    return json.loads(row["body"])


def at_revision(desk, rev):
    row = desk.find("SELECT body FROM policies WHERE revision=?", (rev,), "历史规则")
    return json.loads(row["body"])


def show(desk, actor, at, body):
    fields(body, (), ("revision",))
    revision = body.get("revision")
    data = latest(desk, at) if revision is None else at_revision(desk, number(revision, "版次", 1))
    return {"policy": data, "digest": fingerprint(data)}
