"""整理已裁决案件的审计材料，并核对引用关系和发行影响。"""
import json

from . import cases, effects
from .contract import array, choice, fields, fingerprint, key, number, require, sha


def _case_header(case, ruling):
    return {
        "id": case["id"], "shop": case["shop"], "policy": case["policy"],
        "opened": case["opened"], "closed": case["closed"], "opened_by": case["opened_by"],
        "decided_by": ruling["decided_by"], "ruling_digest": ruling["digest"],
    }


def _findings(desk, case, ruling):
    verdict = json.loads(ruling["body"])
    require(fingerprint(verdict) == ruling["digest"], "integrity", "裁决记录无法复算")
    results = []
    for item in cases._required_evidence(desk, case["id"]):
        target = item["review"]
        row = desk.find("SELECT * FROM assessments WHERE id=?", (item["assessment"],), "核验记录")
        data = json.loads(row["evidence"])
        proof = verdict[target]
        require(item["digest"] == fingerprint(data) == proof["evidence"],
                "integrity", "裁决与原核验记录不匹配")
        original = desk.find("SELECT fingerprint,stars FROM reviews WHERE id=?", (target,), "原评价")
        source = None
        if proof["source"]:
            source = desk.find("""
                SELECT id,kind,digest,author,recorded,withdrawn
                FROM case_evidence WHERE case_id=? AND review=? AND digest=?
            """, (case["id"], target, proof["source"]), "裁决来源")
        assessments = {
            "id": row["id"], "digest": row["digest"], "checked": row["checked"], "purchase": data["purchase"],
            "signals": data["signals"], "related_count": len(data["related"]),
        }
        appeal = desk.row("SELECT id,state,decision,opened,decided FROM appeals WHERE case_id=? AND review=?",
                          case["id"], target)
        reopened = desk.row("""
            SELECT id,status,action,opened,decided FROM review_cases
            WHERE case_id=? AND review=? AND status='ruled' AND action='reopen'
        """, case["id"], target)
        effect = desk.find("SELECT weight,reason,version FROM effects WHERE review=?", (target,), "当前影响")
        results.append({
            "review": target, "review_digest": original["fingerprint"], "stars": original["stars"],
            "assessment": assessments, "source": source, "action": proof["action"],
            "basis": proof["basis"], "appeal": appeal, "reopened": reopened, "effect": effect,
        })
    return results


def _publications(desk, shop, answers, limit):
    ids = [item["review"] for item in answers]
    marks = ",".join("?" for _ in ids)
    rows = desk.rows(f"""
        SELECT id,cursor,digest,recorded FROM releases WHERE shop=? AND cursor>=(
            SELECT MIN(seq) FROM score_events WHERE shop=? AND review IN ({marks})
        ) ORDER BY cursor DESC LIMIT ?
    """, shop, shop, *ids, limit)
    results = []
    for row in reversed(rows):
        published = effects.projection(desk, shop, row["cursor"])
        linked = desk.rows(f"""
            SELECT review,SUM(after_weight-before_weight) AS weight,MAX(version) AS version,
                   MAX(seq) AS through
            FROM score_events WHERE shop=? AND seq<=? AND review IN ({marks})
            GROUP BY review ORDER BY review
        """, shop, row["cursor"], *ids)
        results.append({
            "id": row["id"], "cursor": row["cursor"], "digest": row["digest"], "recorded": row["recorded"],
            "score": published, "related_impact": linked,
        })
    return results


def export(desk, actor, at, body):
    fields(body, ("case",), ("publications",))
    case = cases.load(desk, actor, body["case"])
    require(case["status"] == "ruled" and case["closed"] <= at, "state", "仅可导出已完成裁决的案件")
    ruling = desk.find("SELECT * FROM case_rulings WHERE case_id=?", (case["id"],), "裁决")
    findings = _findings(desk, case, ruling)
    require(findings, "integrity", "裁决没有对应评价")
    limit = number(body.get("publications", 10), "可追溯发布数", 0, 50)
    report = {
        "format": 1, "case": _case_header(case, ruling), "created": at, "findings": findings,
        "publications": _publications(desk, case["shop"], findings, limit),
    }
    stamp = fingerprint(report)
    verify({"packet": report, "expected": stamp, "shop": case["shop"]})
    return {"packet": report, "digest": stamp}


def _validate_case(specimen):
    case = fields(specimen["case"], ("id", "shop", "policy", "opened", "closed",
                                    "opened_by", "decided_by", "ruling_digest"))
    for field in ("id", "shop", "opened_by", "decided_by"):
        key(case[field], field)
    number(case["policy"], "规则版次", 1)
    opened = number(case["opened"], "立案时刻")
    closed = number(case["closed"], "结案时刻", opened)
    sha(case["ruling_digest"], "裁决摘要")
    require(case["opened_by"] != case["decided_by"], "integrity", "立案与裁决经办须分离")
    number(specimen["created"], "材料制作时间", closed)
    return case


def _validate_appeal(appeal, case):
    fields(appeal, ("id", "state", "decision", "opened", "decided"))
    key(appeal["id"], "申诉")
    state = choice(appeal["state"], ("pending","decided"), "申诉状态")
    opened = number(appeal["opened"], "申诉时刻", case["closed"])
    if state == "decided":
        choice(appeal["decision"], ("reinstate", "uphold"), "申诉决定")
        number(appeal["decided"], "申诉裁决时刻", opened)
    else:
        require(appeal["decision"] is None and appeal["decided"] is None,
                "integrity", "办理中不应有申诉决定")


def _validate_finding(item, case):
    fields(item, ("review", "review_digest", "stars", "assessment", "source", "action",
                  "basis", "appeal", "reopened", "effect"))
    review = key(item["review"], "评价")
    sha(item["review_digest"], "评价摘要")
    number(item["stars"], "星级", 1, 5)
    fact = fields(item["assessment"], ("id", "digest", "checked", "purchase", "signals", "related_count"))
    number(fact["id"], "核验编号", 1)
    sha(fact["digest"], "核验摘要")
    number(fact["checked"], "核验时刻", upper=case["closed"])
    choice(fact["purchase"], ("verified", "missing", "unconfirmed", "mismatch", "outside-window"), "核验结果")
    signals = array(fact["signals"], "检测线索", 0, 10)
    for signal in signals:
        key(signal, "检测线索")
    number(fact["related_count"], "关联数")
    action = choice(item["action"], ("retain", "exclude"), "裁决")
    basis = choice(item["basis"], ("legitimate", "insufficient", "verified-ineligible"), "依据")
    require((action == "exclude") == (basis == "verified-ineligible"), "integrity", "裁决与依据互不对应")
    source = item["source"]
    if action == "exclude":
        fields(source, ("id", "kind", "digest", "author", "recorded", "withdrawn"))
        key(source["id"], "独立证据")
        key(source["author"], "证据提交方")
        sha(source["digest"], "来源摘要")
        choice(source["kind"], ("source-disavowed", "service-mismatch"), "来源结论")
        number(source["recorded"], "来源记录时刻", upper=case["closed"])
        require(source["author"] != case["decided_by"] and source["withdrawn"] is None,
                "integrity", "决定缺少独立有效的来源证据")
    else:
        require(source is None and item["appeal"] is None, "integrity", "保留结果不应有排除证据或申诉")
    impact = fields(item["effect"], ("weight", "reason", "version"))
    weight = number(impact["weight"], "权重", 0, 100)
    number(impact["version"], "权重版次", 1)
    reason = choice(impact["reason"], ("purchase-verified", "purchase-unverified", "case-excluded"), "影响依据")
    appeal = item["appeal"]
    if appeal is not None:
        _validate_appeal(appeal, case)
    reopened = item["reopened"]
    if reopened is not None:
        fields(reopened, ("id", "status", "action", "opened", "decided"))
        key(reopened["id"], "重核案件")
        number(reopened["opened"], "重核立案时刻", case["closed"])
        require(reopened["status"] == "ruled" and reopened["action"] == "reopen"
                and reopened["decided"] is not None and reopened["decided"] >= reopened["opened"],
                "integrity", "来源更正重核记录不完整")
    superseded = (appeal is not None and appeal["decision"] == "reinstate") or reopened is not None
    excluded = action == "exclude" and not superseded
    require(excluded == (reason == "case-excluded") and (not excluded or weight == 0),
            "integrity", "当前计分与最后有效裁决不一致")
    return review, item["stars"]


def _validate_publications(specimen, stars):
    last = 0
    for item in array(specimen["publications"], "历史发布", 0, 50):
        fields(item, ("id", "cursor", "digest", "recorded", "score", "related_impact"))
        key(item["id"], "发布")
        last = number(item["cursor"], "有序评分游标", last+1)
        sha(item["digest"], "历史发布摘要")
        number(item["recorded"], "发布时刻", upper=specimen["created"])
        total = 0
        points = 0
        used = set()
        for subject in array(item["related_impact"], "案件相关影响", 0, len(stars)):
            fields(subject, ("review", "weight", "version", "through"))
            review = key(subject["review"], "评价")
            require(review in stars and review not in used, "integrity", "影响引用超出案件范围或重复")
            used.add(review)
            value = number(subject["weight"], "原版权重", 0, 100)
            number(subject["version"], "原版影响版次", 1)
            number(subject["through"], "原版影响游标", 1, last)
            total += value
            points += value * stars[review]
        aggregate = fields(item["score"], ("weighted", "weight", "revisions", "counted_reviews", "rating"))
        require(number(aggregate["weight"], "合计权重") >= total
                and number(aggregate["weighted"], "合计评分") >= points,
                "integrity", "案件部分贡献超过公开总量")


def verify(body):
    fields(body, ("packet", "expected"), ("shop",))
    data = fields(body["packet"], ("format", "case", "created", "findings", "publications"))
    number(data["format"], "材料格式", 1, 1)
    case = _validate_case(data)
    expected = sha(body["expected"], "独立存放的材料摘要")
    require(fingerprint(data) == expected, "integrity", "材料摘要与原承诺不符")
    if "shop" in body:
        require(key(body["shop"], "预期商家") == case["shop"], "scope", "材料属于不同商家")
    stars = {}
    for item in array(data["findings"], "案件事实", 1, 500):
        review, rating = _validate_finding(item, case)
        require(review not in stars, "duplicate", "案件材料重复含同一评价")
        stars[review] = rating
    _validate_publications(data, stars)
    return {"case": case["id"], "shop": case["shop"], "reviews": len(stars), "digest": expected}


def history(desk, actor, _at, body):
    fields(body, ("case",), ("after", "limit"))
    case = cases.load(desk, actor, body["case"])
    require(case["status"] == "ruled", "state", "案件尚未裁决")
    start = number(body.get("after", 0), "历史游标")
    size = number(body.get("limit", 20), "页长", 1, 100)
    found = desk.rows("""
        SELECT e.* FROM score_events e JOIN case_reviews r ON r.review=e.review
        WHERE r.case_id=? AND e.seq>? ORDER BY e.seq LIMIT ?
    """, case["id"], start, size+1)
    latest = desk.scalar("SELECT MAX(cursor) FROM releases WHERE shop=?", case["shop"]) or 0
    results = []
    for row in found[:size]:
        results.append({
            "review": row["review"], "before": row["before_weight"], "after": row["after_weight"],
            "at": row["recorded"], "seq": row["seq"], "reason": row["reason"],
            "after_ruling": row["recorded"] >= case["closed"], "published": row["seq"] <= latest,
        })
    return {"case": case["id"], "ruling_at": case["closed"], "items": results,
            "next": results[-1]["seq"] if len(found)>size else None}
