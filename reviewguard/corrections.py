"""受理来源组织对旧核验证据适用范围的更正，并办理受影响已办决定的重新复核。

来源只能更正自己早先提交的证据；更正可以指向已结案（已裁决）案件。系统按裁决
引用关系找出曾依赖该证据的已办排除，交由独立复核者逐案重办。旧发布件始终保留为
历史；仅当重核完成后才写入新的权重版本，仍有未决更正的商家暂停发布新评分。
"""
import json

from . import assess, effects, rules
from .contract import (
    choice, encode, fields, fingerprint, key, keys, number, require, sha, text,
)

CORRECTION_KINDS = ("scope-revoked", "scope-restricted")
REVIEW_ACTIONS = ("uphold", "reopen")


def _evidence_row(desk, evidence_id):
    return desk.find("SELECT * FROM case_evidence WHERE id=?", (key(evidence_id, "核验证据"),), "核验证据")


def _ruling_for(desk, case_id, review):
    record = desk.row("SELECT * FROM case_rulings WHERE case_id=?", case_id)
    if record is None:
        return None, None
    payload = json.loads(record["body"])
    return record, payload.get(review)


def _current_exclusion(desk, case_id, review):
    """该评价在原案中的排除是否仍是当前有效处置。

    受理中的申诉不改判当前处置（更正仍可受理，但重核立案让位于申诉渠道）；
    只有申诉终局恢复后，原排除才不再有效。
    """
    row = desk.row("""
        SELECT r.disposition FROM case_reviews r JOIN cases c ON c.id=r.case_id
        WHERE r.case_id=? AND r.review=?
    """, case_id, review)
    if not row or row["disposition"] != "exclude":
        return False
    appeal = desk.row("SELECT state,decision FROM appeals WHERE case_id=? AND review=?", case_id, review)
    if appeal and appeal["state"] == "decided" and appeal["decision"] == "reinstate":
        return False
    effect = desk.row("SELECT reason FROM effects WHERE review=?", review)
    return bool(effect and effect["reason"] == "case-excluded")


def affected_decisions(desk, evidence_row):
    """找出曾在已发布裁决中引用该证据、且排除结果当前仍有效的评价范围。"""
    rows = desk.rows("""
        SELECT j.case_id,j.decided,j.body,j.digest AS ruling_digest,e.review,
               c.shop,c.opened,c.closed
        FROM case_evidence e
        JOIN case_rulings j ON j.case_id=e.case_id
        JOIN cases c ON c.id=j.case_id
        WHERE e.id=? AND c.status='ruled'
        ORDER BY j.decided,j.case_id,e.review
    """, evidence_row["id"])
    found = []
    for row in rows:
        verdict = json.loads(row["body"])
        decision = verdict.get(row["review"])
        if not decision or decision.get("action") != "exclude" or decision.get("source") != evidence_row["digest"]:
            continue
        if not _current_exclusion(desk, row["case_id"], row["review"]):
            continue
        review = desk.find("SELECT * FROM reviews WHERE id=?", (row["review"],), "评价")
        found.append({
            "case_id": row["case_id"], "review": row["review"], "shop": row["shop"],
            "review_digest": review["fingerprint"], "ruling_digest": row["ruling_digest"],
            "ruled_at": row["closed"],
        })
    return found


def submit(desk, actor, at, body):
    fields(body, ("id", "evidence", "digest", "kind", "observed", "reason"), ("scope",))
    id_value = key(body["id"], "来源更正")
    proof = _evidence_row(desk, evidence_id=body["evidence"])
    case = desk.find("SELECT * FROM cases WHERE id=?", (proof["case_id"],), "案件")
    actor.scope(case["shop"])
    require(proof["author"] == actor.id, "permissions", "只有证据原提交来源可以更正其适用范围")
    require(sha(body["digest"], "证据摘要") == proof["digest"], "conflict", "证据摘要不匹配")
    require(proof["kind"] in ("source-disavowed", "service-mismatch"),
            "decision", "只有否定性来源结论可以作范围更正")
    kind = choice(body["kind"], CORRECTION_KINDS, "更正类别")
    observed = number(body["observed"], "来源更正核验时刻", proof["observed"], at)
    reason = text(body["reason"], "来源更正依据")
    scope = None
    if kind == "scope-restricted":
        scope = keys(body["scope"], "仍成立的订单范围", 1, 500) if "scope" in body else None
        require(scope, "format", "范围收窄须列明否定结论仍适用的订单代号")
    else:
        require("scope" not in body, "format", "整体撤回不应附带订单范围")
    existing = desk.row("SELECT * FROM source_corrections WHERE id=?", id_value)
    snapshot = {
        "id": id_value, "evidence": proof["id"], "evidence_digest": proof["digest"],
        "case": proof["case_id"], "review": proof["review"], "author": actor.id,
        "observed": observed, "kind": kind, "scope": scope, "reason": reason,
    }
    stamp = fingerprint(snapshot)
    if existing:
        require(existing["digest"] == stamp and existing["author"] == actor.id,
                "conflict", "更正编号已被用于其他事实")
        return {"id": id_value, "digest": stamp, "replayed": True,
                "state": existing["state"], "affected": _affected_summary(desk, id_value)}
    prior_at = desk.scalar(
        "SELECT COALESCE(MAX(recorded),0) FROM source_corrections WHERE evidence=?", proof["id"])
    require(at >= max(prior_at, proof["recorded"]), "time", "来源更正时点不能早于原证据或前次更正")
    decisions = affected_decisions(desk, proof)
    prior_reviews = desk.rows("""
        SELECT rc.id,rc.status FROM review_cases rc
        JOIN source_corrections sc ON sc.id=rc.correction
        WHERE sc.evidence=?
    """, proof["id"])
    require(decisions or prior_reviews, "decision", "该证据没有可更正的已办排除或既有重核")
    desk.change("""
        INSERT INTO source_corrections(id,evidence,author,recorded,observed,kind,reason,body,digest,state)
        VALUES (?,?,?,?,?,?,?,?,?,?)
    """, id_value, proof["id"], actor.id, at, observed, kind, reason, encode(snapshot), stamp, "open")
    # 同一证据若已有重核案件，新的有效更正在其重办前使已决案件回到待办，并把原更正重新打开。
    desk.change("""
        UPDATE review_cases SET status='pending' WHERE correction IN (
            SELECT id FROM source_corrections WHERE evidence=?
        ) AND status='ruled'
    """, proof["id"])
    desk.change("UPDATE source_corrections SET state='open',closed=NULL WHERE evidence=? AND id<>?",
                proof["id"], id_value)
    desk.event(actor, at, "correct-evidence", id_value, evidence=proof["id"],
               case=proof["case_id"], review=proof["review"], kind=kind,
               affected=len(decisions), reopened_reviews=len(prior_reviews))
    return {"id": id_value, "digest": stamp, "replayed": False, "state": "open",
            "affected": _affected_summary(desk, id_value)}


def _load_correction(desk, actor, id_value):
    row = desk.find("SELECT * FROM source_corrections WHERE id=?", (key(id_value, "来源更正"),), "来源更正")
    case = desk.find("SELECT * FROM cases WHERE id=?",
                     (desk.row("SELECT case_id FROM case_evidence WHERE id=?", row["evidence"])["case_id"],), "案件")
    actor.scope(case["shop"])
    return row, case


def _affected_summary(desk, correction_id):
    rows = desk.rows("""
        SELECT rc.case_id AS case_id, rc.review, rc.id AS review_case, rc.status
        FROM review_cases rc WHERE rc.correction=? ORDER BY rc.id
    """, correction_id)
    return rows


def open_review(desk, actor, at, body):
    fields(body, ("id", "correction", "purpose"))
    id_value = key(body["id"], "重核案件")
    correction, original_case = _load_correction(desk, actor, body["correction"])
    require(correction["state"] == "open", "state", "来源更正已收口，不能再立案重核")
    purpose = text(body["purpose"], "重核立案缘由")
    proof = desk.find("SELECT * FROM case_evidence WHERE id=?", (correction["evidence"],), "核验证据")
    targets = affected_decisions(desk, proof)
    require(targets, "decision", "该更正没有仍在生效、需要重核的排除")
    merchant = desk.shop(original_case["shop"])
    actor.independent(merchant["organization"])
    actor.independent(desk.member(correction["author"])["organization"])
    actor.independent(desk.member(original_case["opened_by"])["organization"])
    require(not desk.scalar("SELECT 1 FROM review_cases WHERE id=?", id_value), "conflict", "重核案件编号已使用")
    opened = []
    deferred = []
    for target in targets:
        # 已在受理的申诉仍按申诉渠道办理，更正不能替代或绕过它。
        appeal = desk.row("SELECT id,state FROM appeals WHERE case_id=? AND review=?",
                          target["case_id"], target["review"])
        if appeal and appeal["state"] == "pending":
            deferred.append({"case_id": target["case_id"], "review": target["review"],
                             "reason": "pending-appeal"})
            continue
        prior = desk.row("SELECT id,status FROM review_cases WHERE case_id=? AND review=?",
                         target["case_id"], target["review"])
        if prior and prior["status"] in ("pending", "open"):
            continue
        review_case_id = key(
            id_value if len(targets) == 1 else f"{id_value}-{len(opened)+1}", "重核案件")
        desk.change("""
            INSERT INTO review_cases(id,shop,correction,case_id,review,opened_by,opened,purpose,status)
            VALUES (?,?,?,?,?,?,?,?,'open')
        """, review_case_id, merchant["id"], correction["id"], target["case_id"], target["review"],
                    actor.id, at, purpose)
        opened.append(review_case_id)
    require(opened or deferred, "conflict", "受影响范围均已在重核或申诉办理中")
    desk.event(actor, at, "open-review-case", id_value, correction=correction["id"], count=len(opened))
    return {"id": id_value, "opened": opened, "deferred": deferred,
            "affected": _affected_summary(desk, correction["id"])}


def _active_negative_proofs(desk, case_id, review, at, exclude_digest):
    rows = desk.rows("""
        SELECT e.*,m.organization FROM case_evidence e JOIN members m ON m.id=e.author
        WHERE e.case_id=? AND e.review=? AND e.recorded<=? AND e.withdrawn IS NULL AND m.active=1
        ORDER BY e.recorded,e.id
    """, case_id, review, at)
    results = []
    for item in rows:
        if item["digest"] == exclude_digest:
            continue
        if item["kind"] not in ("source-disavowed", "service-mismatch"):
            continue
        # 被任一开放更正覆盖的否定证据，不能作为继续承认排除的独立依据。
        corrected = desk.scalar("""
            SELECT 1 FROM source_corrections WHERE evidence=? AND state='open'
        """, item["id"])
        if corrected:
            continue
        results.append(item)
    return results


def rule_review(desk, actor, at, body):
    fields(body, ("id", "action", "basis"), ("source",))
    review_case = desk.find("SELECT * FROM review_cases WHERE id=?", (key(body["id"], "重核案件"),), "重核案件")
    actor.scope(review_case["shop"])
    correction = desk.find("SELECT * FROM source_corrections WHERE id=?",
                           (review_case["correction"],), "来源更正")
    original = desk.find("SELECT * FROM cases WHERE id=?", (review_case["case_id"],), "原案件")
    for member_id in (review_case["opened_by"], correction["author"], original["opened_by"]):
        actor.independent(desk.member(member_id)["organization"])
    actor.independent(desk.shop(review_case["shop"])["organization"])
    action = choice(body["action"], REVIEW_ACTIONS, "重核处置")
    basis = text(body["basis"], "重核依据")
    require(review_case["status"] in ("open", "pending"), "state", "重核案件当前不可裁决")
    require(correction["state"] == "open", "state", "来源更正已收口")
    require(at >= review_case["opened"], "time", "重核裁决不能早于立案")
    ruling_record, decision = _ruling_for(desk, review_case["case_id"], review_case["review"])
    require(decision and decision["action"] == "exclude", "decision", "原决定不是排除，无需重核")
    source_digest = None
    if action == "uphold":
        source_digest = sha(body["source"], "独立来源证据") if "source" in body else None
        alternatives = _active_negative_proofs(
            desk, review_case["case_id"], review_case["review"], at, decision["source"])
        accepted = [item for item in alternatives if item["digest"] == source_digest]
        require(len(accepted) == 1 and accepted[0]["organization"] != actor.organization,
                "evidence", "维持排除须引用另一仍有效且独立的来源不合格证据")
        # 不改动权重：排除结果继续承认，仅把重核结论留痕。
    else:
        require("source" not in body, "format", "重新复核恢复计分不应再引用否定证据")
        review = desk.find("SELECT * FROM reviews WHERE id=?", (review_case["review"],), "评价")
        policy = rules.latest(desk, at)
        assessment = assess.save(desk, review, policy, at)
        effects.normal(desk, review, json.loads(assessment["evidence"]), policy, at)
    stamp = fingerprint({
        "review_case": review_case["id"], "correction": correction["id"],
        "original_ruling": ruling_record["digest"], "action": action,
        "source": source_digest, "basis": basis,
    })
    desk.change("""
        UPDATE review_cases SET status='ruled',decided_by=?,decided=?,action=?,basis=?,
        source_digest=?,digest=? WHERE id=?
    """, actor.id, at, action, basis, source_digest, stamp, review_case["id"])
    desk.event(actor, at, "rule-review-case", review_case["id"], correction=correction["id"],
               outcome=action, source=source_digest)
    _maybe_close_correction(desk, correction, at)
    return {"id": review_case["id"], "state": "ruled", "action": action, "digest": stamp,
            "correction": _correction_status(desk, correction["id"])}


def _maybe_close_correction(desk, correction, at):
    pending = desk.scalar("""
        SELECT COUNT(*) FROM review_cases rc
        JOIN source_corrections sc ON sc.id=rc.correction
        WHERE sc.evidence=? AND rc.status IN ('open','pending')
    """, correction["evidence"])
    if pending:
        return
    # 让位于受理中申诉的受影响范围，在申诉终局前不算收口。
    proof = desk.row("SELECT * FROM case_evidence WHERE id=?", correction["evidence"])
    for target in affected_decisions(desk, proof):
        appeal = desk.row("SELECT state FROM appeals WHERE case_id=? AND review=?",
                          target["case_id"], target["review"])
        if appeal and appeal["state"] == "pending":
            return
    desk.change("""
        UPDATE source_corrections SET state='resolved',closed=?
        WHERE evidence=? AND state='open'
    """, at, correction["evidence"])


def show_correction(desk, actor, _at, body):
    fields(body, ("id",))
    row, case = _load_correction(desk, actor, body["id"])
    payload = json.loads(row["body"])
    require(fingerprint(payload) == row["digest"], "integrity", "来源更正存档与摘要不符")
    proof = desk.find("SELECT id,kind,digest,author,withdrawn FROM case_evidence WHERE id=?",
                      (row["evidence"],), "核验证据")
    return {
        "id": row["id"], "state": row["state"], "recorded": row["recorded"], "observed": row["observed"],
        "kind": row["kind"], "reason": row["reason"], "closed": row["closed"],
        "correction": payload, "evidence": proof, "original_case": case["id"],
        "review_cases": _affected_summary(desk, row["id"]),
    }


def _correction_status(desk, correction_id):
    row = desk.find("SELECT id,state,evidence FROM source_corrections WHERE id=?",
                    (correction_id,), "来源更正")
    pending = desk.scalar("""
        SELECT COUNT(*) FROM review_cases rc JOIN source_corrections sc ON sc.id=rc.correction
        WHERE sc.evidence=? AND rc.status IN ('open','pending')
    """, row["evidence"])
    return {"id": row["id"], "state": row["state"], "pending_reviews": pending}


def page(desk, actor, _at, body):
    fields(body, ("shop",), ("state", "after", "limit"))
    shop = desk.shop(body["shop"])["id"]
    actor.scope(shop)
    state = choice(body["state"], ("open", "resolved"), "更正状态") if "state" in body else None
    after = key(body["after"], "更正游标") if "after" in body else ""
    limit = number(body.get("limit", 30), "页长", 1, 100)
    rows = desk.rows("""
        SELECT sc.id,sc.evidence,sc.kind,sc.state,sc.recorded,sc.closed,sc.digest
        FROM source_corrections sc
        JOIN case_evidence e ON e.id=sc.evidence
        JOIN cases c ON c.id=e.case_id
        WHERE c.shop=? AND sc.id>? AND (? IS NULL OR sc.state=?)
        ORDER BY sc.id LIMIT ?
    """, shop, after, state, state, limit + 1)
    items = rows[:limit]
    return {"shop": shop, "items": items, "next": items[-1]["id"] if len(rows) > limit else None}


def show_review(desk, actor, _at, body):
    fields(body, ("id",))
    row = desk.find("SELECT * FROM review_cases WHERE id=?", (key(body["id"], "重核案件"),), "重核案件")
    actor.scope(row["shop"])
    result = {k: row[k] for k in (
        "id", "shop", "correction", "case_id", "review", "opened_by", "opened",
        "status", "decided_by", "decided", "action", "basis", "source_digest", "digest")}
    return result


def review_queue(desk, actor, _at, body):
    fields(body, ("shop",), ("state", "after", "limit"))
    shop = desk.shop(body["shop"])["id"]
    actor.scope(shop)
    state = choice(body["state"], ("open", "pending", "ruled"), "重核状态") if "state" in body else None
    after = key(body["after"], "重核游标") if "after" in body else ""
    limit = number(body.get("limit", 30), "页长", 1, 100)
    rows = desk.rows("""
        SELECT id,correction,case_id,review,opened,status,decided,action
        FROM review_cases WHERE shop=? AND id>? AND (? IS NULL OR status=?)
        ORDER BY id LIMIT ?
    """, shop, after, state, state, limit + 1)
    items = rows[:limit]
    return {"shop": shop, "items": items, "next": items[-1]["id"] if len(rows) > limit else None}


def open_holds(desk, shop):
    """该商家是否存在尚未经重核收口的来源更正（发布暂停依据）。"""
    return desk.rows("""
        SELECT sc.id,sc.evidence,sc.kind,sc.recorded,
               (SELECT COUNT(*) FROM review_cases rc
                 WHERE rc.correction=sc.id AND rc.status IN ('open','pending')) AS pending_reviews
        FROM source_corrections sc
        JOIN case_evidence e ON e.id=sc.evidence
        JOIN cases c ON c.id=e.case_id
        WHERE c.shop=? AND sc.state='open'
        ORDER BY sc.recorded,sc.id
    """, shop)
