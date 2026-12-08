#!/usr/bin/env python3
"""pis-agent CLI：给个人 Agent 调用的确定性工具，输出 JSON。"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys

from .core import Store


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pis-agent")
    parser.add_argument("--data-dir", default=os.environ.get("PIS_AGENT_DATA_DIR", "~/pis-data"))
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("project-create"); p.add_argument("name")
    p.add_argument("--code-prefix"); p.add_argument("--stage", default="实施")
    p.add_argument("--alias", action="append", default=[])
    sub.add_parser("project-list")
    p = sub.add_parser("project-alias"); p.add_argument("project_id"); p.add_argument("alias")
    p = sub.add_parser("project-stage"); p.add_argument("project_id"); p.add_argument("stage")

    p = sub.add_parser("entry-add"); p.add_argument("text")
    p.add_argument("--project-id"); p.add_argument("--kind", default="进展")
    p.add_argument("--idempotency-key")
    p = sub.add_parser("entry-list")
    p.add_argument("--project-id"); p.add_argument("--work-date"); p.add_argument("--inbox", action="store_true")
    p = sub.add_parser("entry-move"); p.add_argument("entry_id"); p.add_argument("project_id")

    p = sub.add_parser("item-create"); p.add_argument("project_id"); p.add_argument("title")
    p.add_argument("--kind", default="problem"); p.add_argument("--owner-side")
    p.add_argument("--waiting-on"); p.add_argument("--due-date"); p.add_argument("--due-text")
    p.add_argument("--blocking-release", action="store_true"); p.add_argument("--next-action")
    p.add_argument("--idempotency-key")
    p = sub.add_parser("item-merge"); p.add_argument("item_id"); p.add_argument("into_id")
    p = sub.add_parser("item-list"); p.add_argument("project_id")
    p.add_argument("--status"); p.add_argument("--include-closed", action="store_true")
    p = sub.add_parser("item-status"); p.add_argument("item_id"); p.add_argument("status")
    p.add_argument("--note"); p.add_argument("--waiting-on"); p.add_argument("--force", action="store_true")
    p.add_argument("--idempotency-key")
    p = sub.add_parser("checklist-add"); p.add_argument("item_id"); p.add_argument("names", nargs="+")
    p = sub.add_parser("checklist-status"); p.add_argument("checklist_id"); p.add_argument("status")
    p.add_argument("--blocked-on")
    p = sub.add_parser("checklist-list"); p.add_argument("item_id")

    p = sub.add_parser("today"); p.add_argument("--project-id"); p.add_argument("--date")
    p = sub.add_parser("ping-due"); p.add_argument("--project-id")
    p = sub.add_parser("ping-sent"); p.add_argument("item_id"); p.add_argument("--idempotency-key")

    p = sub.add_parser("report-build"); p.add_argument("project_id")
    p.add_argument("--kind", default="daily"); p.add_argument("--date")
    p.add_argument("--template-name"); p.add_argument("--idempotency-key")
    p = sub.add_parser("report-status"); p.add_argument("report_id"); p.add_argument("status")

    p = sub.add_parser("export-items"); p.add_argument("project_id")
    p.add_argument("--format", default="xlsx", choices=["xlsx", "csv", "md"])
    p.add_argument("--status"); p.add_argument("--exclude-closed", action="store_true")
    p = sub.add_parser("deliverable"); p.add_argument("project_id")
    p.add_argument("--start"); p.add_argument("--end")
    p = sub.add_parser("push"); p.add_argument("report_id")
    p.add_argument("--send", action="store_true")
    p.add_argument("--confirm-repeat", action="store_true")

    p = sub.add_parser("undo"); p.add_argument("change_id")
    sub.add_parser("doctor")
    sub.add_parser("backup")

    args = parser.parse_args(argv)
    store = Store(args.data_dir)
    result = {"ok": False, "reason": "unknown_command"}
    try:
        cmd = args.cmd
        if cmd == "project-create":
            result = store.project_create(args.name, args.code_prefix, args.stage, args.alias)
        elif cmd == "project-list":
            result = store.project_list()
        elif cmd == "project-alias":
            result = store.project_alias_add(args.project_id, args.alias)
        elif cmd == "project-stage":
            result = store.project_stage_set(args.project_id, args.stage)
        elif cmd == "entry-add":
            result = store.entry_add(args.text, project_id=args.project_id, kind=args.kind, idempotency_key=args.idempotency_key)
        elif cmd == "entry-list":
            result = store.entry_list(args.project_id, args.work_date, args.inbox)
        elif cmd == "entry-move":
            result = store.entry_move(args.entry_id, args.project_id)
        elif cmd == "item-create":
            result = store.item_create(args.project_id, args.title, args.kind, args.owner_side,
                                       args.waiting_on, args.due_date, args.due_text,
                                       args.blocking_release, args.next_action, idempotency_key=args.idempotency_key)
        elif cmd == "item-merge":
            result = store.item_merge(args.item_id, args.into_id)
        elif cmd == "item-list":
            result = store.item_list(args.project_id, args.status, args.include_closed)
        elif cmd == "item-status":
            result = store.item_set_status(args.item_id, args.status, args.note,
                                           args.force, args.waiting_on, idempotency_key=args.idempotency_key)
        elif cmd == "checklist-add":
            result = store.checklist_add(args.item_id, args.names)
        elif cmd == "checklist-status":
            result = store.checklist_set_status(args.checklist_id, args.status, args.blocked_on)
        elif cmd == "checklist-list":
            result = store.checklist_list(args.item_id)
        elif cmd == "today":
            result = store.today_list(args.date, args.project_id)
        elif cmd == "ping-due":
            result = store.ping_due(project_id=args.project_id)
        elif cmd == "ping-sent":
            result = store.ping_sent(args.item_id, idempotency_key=args.idempotency_key)
        elif cmd == "report-build":
            result = store.report_build(args.project_id, args.kind, args.date, template_name=args.template_name, idempotency_key=args.idempotency_key)
        elif cmd == "report-status":
            result = store.report_set_status(args.report_id, args.status)
        elif cmd == "export-items":
            result = store.export_items(args.project_id, args.format, status=args.status, include_closed=not args.exclude_closed)
        elif cmd == "deliverable":
            result = store.compose_deliverable(args.project_id, args.start, args.end)
        elif cmd == "push":
            result = store.push_outbound(args.report_id, os.environ.get("DINGTALK_WEBHOOK_URL"), os.environ.get("DINGTALK_WEBHOOK_SECRET"), args.send, confirm_repeat=args.confirm_repeat)
        elif cmd == "undo":
            result = store.undo(args.change_id)
        elif cmd == "doctor":
            result = store.doctor()
        elif cmd == "backup":
            result = store.backup()
        else:
            result = {"ok": False, "reason": "unknown_command"}
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc) or "busy" in str(exc):
            result = {"ok": False, "reason": "busy", "hint": "数据库被占用，请稍后重试"}
        else:
            raise
    finally:
        store.close()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
