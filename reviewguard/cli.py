"""通过本地 JSON 来件办理评价安全审查。"""
import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

from . import appeals, assess, audit, cases, corrections, evidence, feeds, intake, notices, packet, publication, reconcile, regression, report, reweight, rules
from .contract import Rejected, encode, number, read, require
from .ledger import Desk, ROLES, add_member, add_shop, disable_member


MUTATIONS = {
    "register-stream": ({"admin"}, feeds.register),
    "close-stream": ({"admin"}, feeds.close),
    "rotate-stream": ({"admin"}, feeds.rotate),
    "receive-source": ({"intake"}, feeds.receive),
    "request-reweight": ({"investigator"}, reweight.request),
    "commit-reweight": ({"auditor"}, reweight.commit),
    "cancel-reweight": ({"investigator"}, reweight.cancel),
    "issue-notice": ({"auditor"}, notices.issue),
    "ack-notice": ({"seller"}, notices.acknowledge),
    "add-shop": ({"admin"}, add_shop),
    "add-member": ({"admin"}, add_member),
    "disable-member": ({"admin"}, disable_member),
    "install-policy": ({"admin"}, rules.install),
    "register-delivery": ({"intake"}, intake.delivery),
    "correct-delivery": ({"intake"}, intake.correct_delivery),
    "receive-review": ({"intake"}, intake.receive),
    "receive-batch": ({"intake"}, intake.receive_batch),
    "rescan": ({"investigator"}, assess.rescan),
    "open-case": ({"investigator"}, cases.open_case),
    "refresh-case": ({"investigator"}, cases.refresh),
    "dismiss-case": ({"investigator"}, cases.dismiss),
    "submit-evidence": ({"intake"}, evidence.submit),
    "withdraw-evidence": ({"intake"}, evidence.withdraw),
    "correct-evidence": ({"intake"}, corrections.submit),
    "open-review-case": ({"investigator"}, corrections.open_review),
    "rule-review-case": ({"adjudicator"}, corrections.rule_review),
    "rule-case": ({"adjudicator"}, cases.rule_case),
    "submit-appeal": ({"seller", "intake"}, appeals.submit),
    "decide-appeal": ({"adjudicator"}, appeals.decide),
    "publish-score": ({"auditor"}, publication.issue),
}
ALL = set(ROLES)
PRIVATE = ALL - {"seller"}
READS = {
    "source-stream": ({"admin", "intake", "auditor"}, feeds.show),
    "verify-source": ({"admin", "auditor"}, feeds.verify),
    "preview-reweight": ({"investigator", "auditor"}, reweight.preview),
    "reweight": ({"investigator", "auditor"}, reweight.show),
    "reweight-history": ({"investigator", "auditor"}, reweight.page),
    "notice": ({"seller", "auditor"}, notices.read),
    "notices": ({"seller", "auditor"}, notices.page),
    "shadow-policy": ({"auditor", "investigator"}, regression.shadow),
    "compare-published": ({"auditor"}, regression.compare_published),
    "inspect-evidence": ({"auditor"}, reconcile.inspect),
    "explain-evidence": ({"auditor"}, reconcile.explain),
    "case-packet": ({"auditor"}, packet.export),
    "source-trace": ({"auditor"}, report.source_trace),
    "purchase-changes": ({"auditor", "investigator"}, report.purchase_changes),
    "saved-rule-drift": ({"auditor", "investigator"}, regression.inspect_saved_rule),
    "case-effects": ({"auditor"}, packet.history),
    "policy-usage": ({"auditor"}, reconcile.policy_usage),
    "policy": (ALL, rules.show),
    "show-review": (ALL, intake.show_review),
    "assessment-history": (PRIVATE, assess.history),
    "case": (ALL, cases.show),
    "cases": (ALL, cases.queue),
    "correction": (PRIVATE, corrections.show_correction),
    "corrections": (PRIVATE, corrections.page),
    "review-case": (PRIVATE, corrections.show_review),
    "review-cases": (PRIVATE, corrections.review_queue),
    "evidence": (PRIVATE, evidence.list_evidence),
    "appeal": (ALL, appeals.show),
    "appeals": (ALL, appeals.page),
    "score": (ALL, publication.current),
    "export-score": (ALL, publication.export),
    "score-history": (ALL, publication.history),
    "score-changes": (ALL, publication.changes),
    "review-queue": (PRIVATE, report.review_queue),
    "delivery-history": (PRIVATE, report.delivery_history),
    "case-comparison": (PRIVATE, report.proof_comparison),
    "score-trace": (ALL, report.score_trace),
    "audit-segment": ({"auditor"}, audit.segment),
    "verify-shop": ({"auditor"}, audit.verify_shop),
    "review-basis": ({"auditor"}, audit.review_basis),
}
SOURCE_COMMANDS = {"make-source-key": feeds.make_key, "seal-source": feeds.seal}
OFFLINE = {"verify-score": publication.verify, "verify-segment": audit.verify_segment, "verify-notice": notices.verify, "verify-packet": packet.verify}


def operate(desk, actor_id, command, body, at):
    number(at, "当前时刻")
    declaring = command in MUTATIONS
    use = MUTATIONS if declaring else READS
    require(command in use, "format", "未知经办动作")
    roles, action = use[command]
    with desk.transaction(declaring):
        actor = desk.actor(actor_id, roles)
        return action(desk, actor, at, body)


def _output(value, path):
    serialized = encode(value) + "\n"
    if path is None:
        sys.stdout.write(serialized)
        return
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(serialized)


def main(argv=None):
    parser = argparse.ArgumentParser(description="评价证据完整性审查")
    parser.add_argument("command", choices=sorted(MUTATIONS.keys() | READS.keys() | OFFLINE.keys() | SOURCE_COMMANDS.keys() | {"init"}))
    parser.add_argument("--root", type=Path, help="私有数据库目录")
    parser.add_argument("--actor", help="已登记经办")
    parser.add_argument("--input", type=Path, help="输入 JSON")
    parser.add_argument("--output", type=Path, help="将只读结果写入尚不存在的文件")
    args = parser.parse_args(argv)
    try:
        require(args.output is None or args.command in READS or args.command in OFFLINE,
                "format", "变更命令仅从标准输出返回结果")
        body = read(args.input) if args.input is not None else {}
        if args.command in OFFLINE:
            value = OFFLINE[args.command](body)
        else:
            require(args.root is not None, "format", "需要提供私有工作目录")
            if args.command in SOURCE_COMMANDS:
                value = SOURCE_COMMANDS[args.command](args.root, body)
            elif args.command == "init":
                value = Desk.create(args.root, body)
            else:
                require(args.actor is not None, "format", "需要提供经办身份")
                with Desk(args.root) as desk:
                    value = operate(desk, args.actor, args.command, body, int(time.time()))
        _output(value, args.output)
        return 0
    except Rejected as error:
        code, message = error.code, str(error)
    except FileExistsError:
        code, message = "exists", "结果文件或工作目录已存在"
    except (OSError, sqlite3.Error):
        code, message = "storage", "本地工作目录、来件或数据库不可访问"
    except (ValueError, RecursionError, OverflowError):
        code, message = "format", "输入内容无法处理"
    sys.stderr.write(encode({"error": code, "message": message}) + "\n")
    return 1
