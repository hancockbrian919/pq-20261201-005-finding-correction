"""登记来源独立且适用范围明确的评价资格证据。"""
import json

from .contract import choice, encode, fields, fingerprint, key, number, require, sha, text


KINDS = ("source-confirmed", "source-disavowed", "service-mismatch", "inconclusive")
NEGATIVE = ("source-disavowed", "service-mismatch")


def _candidate(desk, actor, case_id, review_id):
    case = desk.find("SELECT * FROM cases WHERE id=?", (key(case_id, "案件"),), "案件")
    actor.scope(case["shop"])
    review = desk.find("""
        SELECT q.* FROM case_reviews r JOIN reviews q ON q.id=r.review
        WHERE r.case_id=? AND r.review=?
    """, (case["id"], key(review_id, "评价")), "案件评价")
    return case, review


def submit(desk, actor, at, body):
    fields(body, ("id", "case", "review", "kind", "observed", "review_digest", "note"))
    id_value = key(body["id"], "证据")
    case, review = _candidate(desk, actor, body["case"], body["review"])
    actor.independent(desk.shop(case["shop"])["organization"])
    actor.independent(desk.member(case["opened_by"])["organization"])
    kind = choice(body["kind"], KINDS, "来源核验结论")
    observed = number(body["observed"], "核验时刻", review["observed"], at)
    note = text(body["note"], "来源核验依据")
    require(sha(body["review_digest"], "原评价摘要") == review["fingerprint"],
            "integrity", "来源证据未准确引用原始评价")
    payload = {
        "id": id_value,
        "case": case["id"],
        "review": review["id"],
        "review_digest": review["fingerprint"],
        "kind": kind,
        "observed": observed,
        "note": note,
    }
    stamp = fingerprint(payload)
    existing = desk.row("SELECT * FROM case_evidence WHERE id=?", id_value)
    if existing:
        require(existing["digest"] == stamp and existing["author"] == actor.id,
                "conflict", "证据编号已被用于其他事实")
        return {"id": id_value, "digest": stamp, "replayed": True}
    require(case["status"] == "open" and at >= case["opened"], "state", "案件不能接受新证据")
    desk.change("INSERT INTO case_evidence VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                id_value, case["id"], review["id"], actor.id, observed, at, kind, encode(payload), stamp)
    desk.event(actor, at, "submit-evidence", id_value, case=case["id"], review=review["id"], digest=stamp)
    return {"id": id_value, "digest": stamp, "replayed": False}


def withdraw(desk, actor, at, body):
    fields(body, ("id", "digest"))
    row = desk.find("SELECT * FROM case_evidence WHERE id=?", (key(body["id"], "证据"),), "核验证据")
    case, _ = _candidate(desk, actor, row["case_id"], row["review"])
    require(row["author"] == actor.id, "permissions", "只有原提交者可以撤回未裁决的核验证据")
    require(sha(body["digest"], "证据摘要") == row["digest"], "conflict", "证据摘要不匹配")
    require(case["status"] == "open" and at >= row["recorded"], "state", "无法撤回已经收口的证据")
    if row["withdrawn"] is not None:
        return {"id": row["id"], "withdrawn": row["withdrawn"], "replayed": True}
    desk.change("UPDATE case_evidence SET withdrawn=? WHERE id=?", at, row["id"])
    desk.event(actor, at, "withdraw-evidence", row["id"], case=case["id"])
    return {"id": row["id"], "withdrawn": at, "replayed": False}


def active(desk, case, review, at):
    rows = desk.rows("""
        SELECT e.*,m.organization,m.active
        FROM case_evidence e JOIN members m ON m.id=e.author
        WHERE e.case_id=? AND e.review=? AND e.recorded<=? AND e.withdrawn IS NULL
        ORDER BY e.recorded,e.id
    """, case, review, at)
    return [row for row in rows if row["active"]]


def authorize_exclusion(desk, actor, case, review, at, evidence):
    snapshot = active(desk, case, review, at)
    accepted = [item for item in snapshot if item["digest"] == evidence and item["kind"] in NEGATIVE]
    require(len(accepted) == 1 and accepted[0]["organization"] != actor.organization,
            "evidence", "排除需要独立且仍有效的来源不合格证据")
    require(not any(item["kind"] == "source-confirmed" for item in snapshot),
            "evidence", "仍有未收口的相反来源证据")
    # 已被来源提交范围更正、尚未重核收口的否定证据，不得再用于新的排除。
    require(not desk.scalar(
        "SELECT 1 FROM source_corrections WHERE evidence=? AND state='open'", accepted[0]["id"]),
        "evidence", "该来源证据正处于范围更正重核期，不能据此发出新的排除")


def list_evidence(desk, actor, _at, body):
    fields(body, ("case", "review"), ("after", "limit"))
    case, review = _candidate(desk, actor, body["case"], body["review"])
    cursor = key(body["after"], "证据游标") if "after" in body else ""
    limit = number(body.get("limit", 30), "页长", 1, 100)
    fetched = desk.rows("""
        SELECT id,author,observed,recorded,kind,body,digest,withdrawn
        FROM case_evidence WHERE case_id=? AND review=? AND id>? ORDER BY id LIMIT ?
    """, case["id"], review["id"], cursor, limit+1)
    rows = [{**row, "body": json.loads(row["body"])} for row in fetched[:limit]]
    return {"case": case["id"], "review": review["id"], "items": rows,
            "next": rows[-1]["id"] if len(fetched) > limit else None}
