"""管理安全审查台的独立事务、经办资格与证据流水。"""
import os
import sqlite3
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .contract import choice, encode, fields, fingerprint, key, require


ROLES = ("admin", "seller", "intake", "investigator", "adjudicator", "auditor")
SCHEMA = """
CREATE TABLE members (
    id TEXT PRIMARY KEY, organization TEXT NOT NULL, role TEXT NOT NULL,
    shop TEXT, active INTEGER NOT NULL CHECK(active IN (0,1))
);
CREATE TABLE shops (
    id TEXT PRIMARY KEY, organization TEXT NOT NULL, name TEXT NOT NULL
);
CREATE TABLE policies (revision INTEGER PRIMARY KEY, body TEXT NOT NULL, installed INTEGER NOT NULL);
CREATE TABLE deliveries (
    id TEXT PRIMARY KEY, shop TEXT NOT NULL REFERENCES shops(id), customer TEXT NOT NULL,
    service TEXT NOT NULL, completed INTEGER NOT NULL, recorded INTEGER NOT NULL,
    source TEXT NOT NULL REFERENCES members(id), state TEXT NOT NULL
);
CREATE TABLE delivery_corrections (
    id TEXT PRIMARY KEY, delivery TEXT NOT NULL REFERENCES deliveries(id),
    state TEXT NOT NULL, actor TEXT NOT NULL REFERENCES members(id), recorded INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE reviews (
    id TEXT PRIMARY KEY, shop TEXT NOT NULL REFERENCES shops(id), delivery TEXT UNIQUE REFERENCES deliveries(id),
    customer TEXT NOT NULL, service TEXT NOT NULL, stars INTEGER NOT NULL,
    comment TEXT NOT NULL, observed INTEGER NOT NULL, recorded INTEGER NOT NULL,
    origin TEXT NOT NULL REFERENCES members(id), fingerprint TEXT NOT NULL
);
CREATE INDEX reviews_by_shop ON reviews(shop,observed,id);
CREATE TABLE assessments (
    id INTEGER PRIMARY KEY, review TEXT NOT NULL REFERENCES reviews(id), policy INTEGER NOT NULL REFERENCES policies(revision),
    checked INTEGER NOT NULL, evidence TEXT NOT NULL, digest TEXT NOT NULL
);
CREATE INDEX assessments_by_review ON assessments(review,id);
CREATE TABLE cases (
    id TEXT PRIMARY KEY, shop TEXT NOT NULL REFERENCES shops(id), opened INTEGER NOT NULL,
    opened_by TEXT NOT NULL REFERENCES members(id), purpose TEXT NOT NULL, status TEXT NOT NULL,
    policy INTEGER NOT NULL REFERENCES policies(revision), closed INTEGER
);
CREATE TABLE case_reviews (
    case_id TEXT NOT NULL REFERENCES cases(id), review TEXT NOT NULL REFERENCES reviews(id),
    assessment INTEGER NOT NULL REFERENCES assessments(id), disposition TEXT,
    PRIMARY KEY(case_id,review)
);
CREATE TABLE case_evidence (
    id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES cases(id), review TEXT NOT NULL REFERENCES reviews(id),
    author TEXT NOT NULL REFERENCES members(id), observed INTEGER NOT NULL, recorded INTEGER NOT NULL,
    kind TEXT NOT NULL, body TEXT NOT NULL, digest TEXT NOT NULL, withdrawn INTEGER,
    FOREIGN KEY(case_id,review) REFERENCES case_reviews(case_id,review)
);
CREATE INDEX evidence_by_case ON case_evidence(case_id,review,recorded,id);
CREATE TABLE case_rulings (
    case_id TEXT PRIMARY KEY REFERENCES cases(id), decided_by TEXT NOT NULL REFERENCES members(id),
    decided INTEGER NOT NULL, body TEXT NOT NULL, digest TEXT NOT NULL
);
CREATE TABLE appeals (
    id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES cases(id), review TEXT NOT NULL REFERENCES reviews(id),
    opened_by TEXT NOT NULL REFERENCES members(id), opened INTEGER NOT NULL,
    reason TEXT NOT NULL, state TEXT NOT NULL, decision TEXT, decided_by TEXT REFERENCES members(id),
    decided INTEGER, basis TEXT, UNIQUE(case_id,review)
);
CREATE TABLE effects (
    review TEXT PRIMARY KEY REFERENCES reviews(id), weight INTEGER NOT NULL,
    stars INTEGER NOT NULL, reason TEXT NOT NULL, changed INTEGER NOT NULL, version INTEGER NOT NULL,
    policy INTEGER NOT NULL REFERENCES policies(revision)
);
CREATE TABLE score_events (
    seq INTEGER PRIMARY KEY, shop TEXT NOT NULL REFERENCES shops(id), review TEXT NOT NULL REFERENCES reviews(id),
    before_weight INTEGER NOT NULL, after_weight INTEGER NOT NULL, stars INTEGER NOT NULL,
    reason TEXT NOT NULL, recorded INTEGER NOT NULL, version INTEGER NOT NULL,
    policy INTEGER NOT NULL REFERENCES policies(revision), UNIQUE(review,version)
);
CREATE INDEX score_events_by_shop ON score_events(shop,seq);
CREATE INDEX score_events_by_review ON score_events(review,seq);
CREATE TABLE releases (
    id TEXT PRIMARY KEY, shop TEXT NOT NULL REFERENCES shops(id), prior TEXT,
    cursor INTEGER NOT NULL, recorded INTEGER NOT NULL, digest TEXT UNIQUE NOT NULL, body TEXT NOT NULL
);
CREATE INDEX releases_by_shop ON releases(shop,cursor,recorded);
CREATE TABLE batches (id TEXT PRIMARY KEY, actor TEXT NOT NULL, digest TEXT NOT NULL, result TEXT NOT NULL);
CREATE TABLE source_streams (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES members(id), shop TEXT REFERENCES shops(id),
    kind TEXT NOT NULL, created INTEGER NOT NULL, closed INTEGER
);
CREATE TABLE source_versions (
    stream TEXT NOT NULL REFERENCES source_streams(id), edition INTEGER NOT NULL,
    sequence_from INTEGER NOT NULL, installed INTEGER NOT NULL, key_digest TEXT NOT NULL,
    PRIMARY KEY(stream,edition)
);
CREATE TABLE source_imports (
    stream TEXT NOT NULL REFERENCES source_streams(id), seq INTEGER NOT NULL,
    edition INTEGER NOT NULL, prior TEXT, digest TEXT NOT NULL, received INTEGER NOT NULL,
    occasion INTEGER NOT NULL, body TEXT NOT NULL, result TEXT NOT NULL,
    PRIMARY KEY(stream,seq), UNIQUE(stream,digest),
    FOREIGN KEY(stream,edition) REFERENCES source_versions(stream,edition)
);
CREATE TABLE source_reviews (
    stream TEXT NOT NULL, seq INTEGER NOT NULL, review TEXT UNIQUE NOT NULL REFERENCES reviews(id),
    PRIMARY KEY(stream,seq,review), FOREIGN KEY(stream,seq) REFERENCES source_imports(stream,seq)
);
CREATE TABLE source_deliveries (
    stream TEXT NOT NULL, seq INTEGER NOT NULL, delivery TEXT UNIQUE NOT NULL REFERENCES deliveries(id),
    PRIMARY KEY(stream,seq,delivery), FOREIGN KEY(stream,seq) REFERENCES source_imports(stream,seq)
);
CREATE TABLE reweights (
    id TEXT PRIMARY KEY, shop TEXT NOT NULL REFERENCES shops(id), policy INTEGER NOT NULL REFERENCES policies(revision),
    requested INTEGER NOT NULL, actor TEXT NOT NULL REFERENCES members(id), body TEXT NOT NULL,
    digest TEXT NOT NULL, completed INTEGER, state TEXT NOT NULL, applied_by TEXT REFERENCES members(id)
);
CREATE INDEX reweight_shop ON reweights(shop,id);
CREATE TABLE notices (
    id TEXT PRIMARY KEY, shop TEXT NOT NULL REFERENCES shops(id), release TEXT NOT NULL REFERENCES releases(id),
    old_release TEXT REFERENCES releases(id), made INTEGER NOT NULL, actor TEXT NOT NULL REFERENCES members(id),
    digest TEXT NOT NULL, body TEXT NOT NULL, UNIQUE(shop,release)
);
CREATE TABLE acknowledgments (
    notice TEXT NOT NULL REFERENCES notices(id), recipient TEXT NOT NULL REFERENCES members(id),
    at INTEGER NOT NULL, PRIMARY KEY(notice,recipient)
);
CREATE TABLE source_corrections (
    id TEXT PRIMARY KEY, evidence TEXT NOT NULL REFERENCES case_evidence(id),
    author TEXT NOT NULL REFERENCES members(id), recorded INTEGER NOT NULL,
    observed INTEGER NOT NULL, kind TEXT NOT NULL, reason TEXT NOT NULL,
    body TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL,
    closed INTEGER, close_note TEXT
);
CREATE INDEX corrections_by_evidence ON source_corrections(evidence,recorded,id);
CREATE TABLE review_cases (
    id TEXT PRIMARY KEY, shop TEXT NOT NULL REFERENCES shops(id), correction TEXT NOT NULL REFERENCES source_corrections(id),
    case_id TEXT NOT NULL REFERENCES cases(id), review TEXT NOT NULL REFERENCES reviews(id),
    opened_by TEXT NOT NULL REFERENCES members(id), opened INTEGER NOT NULL,
    purpose TEXT NOT NULL, status TEXT NOT NULL, decided_by TEXT REFERENCES members(id),
    decided INTEGER, action TEXT, basis TEXT, source_digest TEXT, digest TEXT,
    UNIQUE(case_id,review)
);
CREATE INDEX review_cases_by_correction ON review_cases(correction,id);
CREATE TABLE journal (
    seq INTEGER PRIMARY KEY, prior TEXT NOT NULL, record TEXT NOT NULL, digest TEXT NOT NULL
);
PRAGMA user_version=2;
"""

MIGRATION_2 = """
CREATE TABLE source_corrections (
    id TEXT PRIMARY KEY, evidence TEXT NOT NULL REFERENCES case_evidence(id),
    author TEXT NOT NULL REFERENCES members(id), recorded INTEGER NOT NULL,
    observed INTEGER NOT NULL, kind TEXT NOT NULL, reason TEXT NOT NULL,
    body TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL,
    closed INTEGER, close_note TEXT
);
CREATE INDEX corrections_by_evidence ON source_corrections(evidence,recorded,id);
CREATE TABLE review_cases (
    id TEXT PRIMARY KEY, shop TEXT NOT NULL REFERENCES shops(id), correction TEXT NOT NULL REFERENCES source_corrections(id),
    case_id TEXT NOT NULL REFERENCES cases(id), review TEXT NOT NULL REFERENCES reviews(id),
    opened_by TEXT NOT NULL REFERENCES members(id), opened INTEGER NOT NULL,
    purpose TEXT NOT NULL, status TEXT NOT NULL, decided_by TEXT REFERENCES members(id),
    decided INTEGER, action TEXT, basis TEXT, source_digest TEXT, digest TEXT,
    UNIQUE(case_id,review)
);
CREATE INDEX review_cases_by_correction ON review_cases(correction,id);
PRAGMA user_version=2;
"""


@dataclass(frozen=True)
class Actor:
    id: str
    organization: str
    role: str
    shop: str | None

    def scope(self, shop):
        require(self.shop is None or self.shop == shop, "scope", "该经办不具有对应商家权限")

    def independent(self, organization):
        require(self.organization != organization, "independence", "该事项需由独立组织办理")


class Desk:
    @classmethod
    def create(cls, root, body):
        fields(body, ("admin", "organization"))
        admin = key(body["admin"], "管理人")
        organization = key(body["organization"], "组织")
        root = Path(root)
        root.mkdir(mode=0o700)
        path = root / "ledger.sqlite"
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        with sqlite3.connect(path) as db:
            db.executescript("BEGIN IMMEDIATE;" + SCHEMA)
            db.execute("INSERT INTO members VALUES (?,?,?,NULL,1)", (admin, organization, "admin"))
        db.close()
        return {"admin": admin, "organization": organization}

    def __init__(self, root):
        root = Path(root)
        self.root = root
        path = root / "ledger.sqlite"
        for item, check in ((root, stat.S_ISDIR), (path, stat.S_ISREG)):
            info = item.lstat()
            require(check(info.st_mode) and not info.st_mode & 0o077, "storage", "工作目录与数据库应为私有")
        self.db = sqlite3.connect(path, isolation_level=None, timeout=8)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA journal_mode=WAL")
            version = self.scalar("PRAGMA user_version")
            require(version in (1, 2), "storage", "审查库版本不受支持")
            if version == 1:
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    self.db.executescript(MIGRATION_2)
                    self.db.commit()
                except BaseException:
                    self.db.rollback()
                    raise
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    @contextmanager
    def transaction(self, write):
        self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def row(self, statement, *args):
        value = self.db.execute(statement, args).fetchone()
        return dict(value) if value is not None else None

    def rows(self, statement, *args):
        return [dict(row) for row in self.db.execute(statement, args)]

    def scalar(self, statement, *args):
        row = self.db.execute(statement, args).fetchone()
        return row[0] if row is not None else None

    def find(self, statement, args, label):
        row = self.row(statement, *args)
        require(row is not None, "missing", f"未登记{label}")
        return row

    def change(self, statement, *args):
        return self.db.execute(statement, args).rowcount

    def actor(self, id_value, roles):
        row = self.member(id_value)
        require(row["active"] and row["role"] in roles, "permissions", "账号未获准办理")
        return Actor(row["id"], row["organization"], row["role"], row["shop"])

    def member(self, id_value):
        return self.find("SELECT * FROM members WHERE id=?", (key(id_value, "经办"),), "经办")

    def shop(self, id_value):
        return self.find("SELECT * FROM shops WHERE id=?", (key(id_value, "商家"),), "商家")

    def event(self, actor, at, action, subject, **detail):
        latest = self.row("SELECT seq,digest FROM journal ORDER BY seq DESC LIMIT 1")
        seq = latest["seq"] + 1 if latest else 1
        prior = latest["digest"] if latest else "0" * 64
        payload = {"at": at, "actor": actor.id, "action": action, "subject": subject, "detail": detail}
        digest = fingerprint({"seq": seq, "prior": prior, "record": payload})
        self.change("INSERT INTO journal VALUES (?,?,?,?)", seq, prior, encode(payload), digest)
        return digest


def add_member(desk, actor, at, body):
    fields(body, ("id", "organization", "role"), ("shop",))
    id_value = key(body["id"], "经办")
    organization = key(body["organization"], "组织")
    role = choice(body["role"], ROLES, "角色")
    shop = body.get("shop")
    require(not desk.scalar("SELECT 1 FROM members WHERE id=?", id_value), "duplicate", "经办编号已用")
    if shop is not None:
        shop_row = desk.shop(shop)
        actor.scope(shop)
        if role == "seller":
            require(shop_row["organization"] == organization, "scope", "商家经办组织与商家不匹配")
    else:
        require(actor.shop is None and role != "seller", "scope", "商家经办必须限定商家")
    require(role != "admin" or shop is None, "scope", "管理员属于全局职责")
    desk.change("INSERT INTO members VALUES (?,?,?,?,1)", id_value, organization, role, shop)
    desk.event(actor, at, "add-member", id_value, role=role, shop=shop)
    return {"id": id_value, "role": role, "shop": shop}


def disable_member(desk, actor, at, body):
    fields(body, ("id",))
    row = desk.member(body["id"])
    actor.scope(row["shop"])
    require(row["id"] != actor.id and row["active"], "permissions", "不能停用自身或已停用经办")
    desk.change("UPDATE members SET active=0 WHERE id=?", row["id"])
    desk.event(actor, at, "disable-member", row["id"])
    return {"id": row["id"], "active": False}


def add_shop(desk, actor, at, body):
    from .contract import text

    fields(body, ("id", "organization", "name"))
    id_value = key(body["id"], "商家编号")
    org = key(body["organization"], "商家组织")
    name = text(body["name"], "商家名称", 120)
    require(not desk.scalar("SELECT 1 FROM shops WHERE id=?", id_value), "duplicate", "商家编号已用")
    desk.change("INSERT INTO shops VALUES (?,?,?)", id_value, org, name)
    desk.event(actor, at, "add-shop", id_value)
    return {"id": id_value, "name": name}
