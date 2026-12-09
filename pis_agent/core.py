"""PIS 现场副驾核心：确定性工具层。

设计依据：需求设计 v0.4。原则：确定性归工具，语言归模型；
多项目强制隔离；归属不猜；报表可溯源；催办不代发。
"""
from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import io
import json
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

SCHEMA_VERSION = 1
LOCAL = timezone(timedelta(hours=8))
WORK_DATE_CUTOFF_HOUR = 4

ITEM_STATUSES = ("todo", "doing", "blocked", "waiting", "resolved", "closed")
TRANSITIONS = {
    "todo": {"doing", "blocked", "waiting", "closed"},
    "doing": {"blocked", "waiting", "resolved", "todo"},
    "blocked": {"doing", "waiting", "resolved"},
    "waiting": {"doing", "blocked", "resolved"},
    "resolved": {"closed", "doing"},
    "closed": {"doing"},
}
CHECKLIST_STATUSES = ("todo", "doing", "blocked", "done")
STATUS_LABELS = {"todo": "待办", "doing": "进行中", "blocked": "阻塞",
                 "waiting": "等待中", "resolved": "已解决", "closed": "已关闭"}
STAGES = ("准备", "实施", "试运行", "上线", "验收", "运维")

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS project(
 id TEXT PRIMARY KEY, code_prefix TEXT NOT NULL, name TEXT NOT NULL,
 stage TEXT NOT NULL DEFAULT '实施', stage_since TEXT, status TEXT NOT NULL DEFAULT 'active',
 report_deadline TEXT NOT NULL DEFAULT '18:30', archived_at TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS project_alias(
 project_id TEXT NOT NULL REFERENCES project(id), alias TEXT NOT NULL,
 PRIMARY KEY(project_id, alias));
CREATE TABLE IF NOT EXISTS stage_log(
 id INTEGER PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id),
 stage TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS item(
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id),
 code TEXT NOT NULL, title TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'problem',
 status TEXT NOT NULL DEFAULT 'todo', owner_side TEXT, waiting_on TEXT,
 due_date TEXT, due_text TEXT, is_blocking_release INTEGER NOT NULL DEFAULT 0,
 next_action TEXT, source_entry_id TEXT, last_touch_at TEXT, next_ping_at TEXT,
 ping_count INTEGER NOT NULL DEFAULT 0, reopen_count INTEGER NOT NULL DEFAULT 0,
 merged_into_id TEXT, closed_reason TEXT, created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL, done_at TEXT, UNIQUE(project_id, code));
CREATE TABLE IF NOT EXISTS checklist_item(
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id),
 item_id TEXT NOT NULL REFERENCES item(id), name TEXT NOT NULL,
 owner_side TEXT, status TEXT NOT NULL DEFAULT 'todo', blocked_on TEXT,
 last_ping_at TEXT, sort_order INTEGER NOT NULL DEFAULT 0,
 completed_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS entry(
 id TEXT PRIMARY KEY, project_id TEXT REFERENCES project(id), item_id TEXT,
 kind TEXT NOT NULL DEFAULT '进展', raw_text TEXT NOT NULL, normalized_text TEXT NOT NULL,
 fingerprint TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'user', source_ref TEXT,
 attribution_source TEXT NOT NULL, extracted_json TEXT,
 extraction_status TEXT NOT NULL DEFAULT 'pending', work_date TEXT NOT NULL,
 created_at TEXT NOT NULL, edited_at TEXT, deleted_at TEXT);
CREATE INDEX IF NOT EXISTS entry_project_date ON entry(project_id, work_date);
CREATE UNIQUE INDEX IF NOT EXISTS entry_fingerprint ON entry(fingerprint) WHERE deleted_at IS NULL;
CREATE TABLE IF NOT EXISTS party(
 id TEXT PRIMARY KEY, display_name TEXT NOT NULL, org TEXT, role TEXT);
CREATE TABLE IF NOT EXISTS project_party(
 project_id TEXT NOT NULL REFERENCES project(id), party_id TEXT NOT NULL REFERENCES party(id),
 PRIMARY KEY(project_id, party_id));
CREATE TABLE IF NOT EXISTS report(
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id),
 kind TEXT NOT NULL, date TEXT NOT NULL, period_start TEXT, period_end TEXT,
 version INTEGER NOT NULL, supersedes_id TEXT, status TEXT NOT NULL DEFAULT 'draft',
 template_name TEXT, template_hash TEXT, body_md TEXT NOT NULL,
 created_at TEXT NOT NULL, sent_at TEXT);
CREATE TABLE IF NOT EXISTS report_sentence(
 report_id TEXT NOT NULL REFERENCES report(id), seq INTEGER NOT NULL,
 text TEXT NOT NULL, entry_id TEXT, entry_text_snapshot TEXT, source TEXT NOT NULL,
 PRIMARY KEY(report_id, seq));
CREATE TABLE IF NOT EXISTS entry_report(
 entry_id TEXT NOT NULL, report_id TEXT NOT NULL, PRIMARY KEY(entry_id, report_id));
CREATE TABLE IF NOT EXISTS change_log(
 change_id TEXT PRIMARY KEY, entity TEXT NOT NULL, entity_id TEXT NOT NULL,
 project_id TEXT, before_json TEXT, after_json TEXT, source TEXT,
 forced INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, undone_at TEXT);
CREATE TABLE IF NOT EXISTS dingtalk_group(
 conversation_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id),
 group_name TEXT, bound_at TEXT NOT NULL, last_message_id TEXT,
 last_message_at TEXT, enabled INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS push_log(
 id INTEGER PRIMARY KEY, report_id TEXT NOT NULL, version INTEGER NOT NULL,
 channel TEXT NOT NULL, target TEXT NOT NULL, msg_key TEXT,
 sent_at TEXT NOT NULL, result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idempotency(
 key TEXT PRIMARY KEY, result_json TEXT NOT NULL, created_at TEXT NOT NULL);
"""


def now_iso() -> str:
    return datetime.now(LOCAL).isoformat(timespec="seconds")


def work_date_of(dt: datetime | None = None) -> date:
    dt = dt or datetime.now(LOCAL)
    d = dt.date()
    if dt.hour < WORK_DATE_CUTOFF_HOUR:
        d -= timedelta(days=1)
    return d


def ok(data, hint=None):
    out = {"ok": True, "data": data}
    if hint:
        out["hint"] = hint
    return out


def err(reason, hint=None):
    out = {"ok": False, "reason": reason}
    if hint:
        out["hint"] = hint
    return out


# ---------- 脱敏 ----------
_BLOCK = [
    ("id_card", re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")),
    ("mobile", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("medical_record_no", re.compile(r"(住院号|病历号|就诊卡号)\s*[:：]?\s*[A-Za-z0-9]{4,}")),
    ("secret", re.compile(r"\b(sk-[A-Za-z0-9]{16,}|SEC[A-Za-z0-9]{16,})\b")),
]
_MASK = [
    ("bed_no", re.compile(r"\d+\s*床")),
    ("patient_ref", re.compile(r"(患者|病人)\s*[\u4e00-\u9fa5]{2,3}(?=[，。；、\s]|$)")),
]
_WARN = [
    ("institution", re.compile(r"[\u4e00-\u9fa5]{2,}(医院|卫生院|疾控中心)")),
]


def redact_check(text: str) -> dict:
    findings = []
    for level, patterns in (("block", _BLOCK), ("mask", _MASK), ("warn", _WARN)):
        for name, pat in patterns:
            for m in pat.finditer(text):
                findings.append({"level": level, "type": name, "span": [m.start(), m.end()]})
    if any(f["level"] == "block" for f in findings):
        verdict = "block"
    elif any(f["level"] == "mask" for f in findings):
        verdict = "mask"
    elif findings:
        verdict = "warn"
    else:
        verdict = "pass"
    return {"verdict": verdict, "findings": findings}


def redact_text(text: str) -> tuple[str, int]:
    """导出等外发场景真正替换 block/mask 命中，返回 (脱敏后文本, 命中数)。"""
    findings = [f for f in redact_check(text)["findings"] if f["level"] in ("block", "mask")]
    if not findings:
        return text, 0
    out = text
    for f in sorted(findings, key=lambda x: x["span"][0], reverse=True):
        start, end = f["span"]
        out = out[:start] + "***" + out[end:]
    return out, len(findings)


# ---------- 日期解析（只接受显式日期） ----------
_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def parse_due(text: str, base: date | None = None):
    """返回 (due_date_iso|None, due_text|None)。歧义表达只存原文。"""
    base = base or work_date_of()
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3])).isoformat(), None
        except ValueError:
            return None, m[0]
    m = re.search(r"(\d{1,2})月(\d{1,2})日", text)
    if m:
        d = date(base.year, int(m[1]), int(m[2]))
        if d < base - timedelta(days=180):
            d = date(base.year + 1, int(m[1]), int(m[2]))
        return d.isoformat(), None
    m = re.search(r"(下周|下星期|本周|这周|周|星期)([一二三四五六日天])", text)
    if m:
        target = _WEEKDAY[m[2]]
        delta = (target - base.weekday()) % 7
        if m[1].startswith("下"):
            # 下周X：目标日在本周已过（target < base）时 delta 已指向下周；
            # 目标日在本周未到（target > base）时再加 7 天；同一天顺延 7 天。
            if delta == 0:
                delta = 7
            elif target > base.weekday():
                delta += 7
        elif delta == 0:
            delta = 0
        return (base + timedelta(days=delta)).isoformat(), None
    if "明天" in text:
        return (base + timedelta(days=1)).isoformat(), None
    if "今天" in text:
        return base.isoformat(), None
    m = re.search(r"(下周|月底前|月底|下个月|尽快|过几天)", text)
    if m:
        return None, m[1]
    return None, None


class Store:
    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir).expanduser()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "backups").mkdir(exist_ok=True)
        (self.data_dir / "exports").mkdir(exist_ok=True)
        (self.data_dir / "templates").mkdir(exist_ok=True)
        (self.data_dir / "reports").mkdir(exist_ok=True)
        self.db_path = self.data_dir / "pis.db"
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.conn.execute(
            "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (?,?)",
            (SCHEMA_VERSION, now_iso()))
        self.conn.commit()

    def close(self):
        self.conn.close()

    # ----- 通用 -----
    def _log_change(self, entity, entity_id, project_id, before, after, source="agent", forced=False):
        cid = uuid4().hex
        self.conn.execute(
            "INSERT INTO change_log VALUES (?,?,?,?,?,?,?,?,?,NULL)",
            (cid, entity, entity_id, project_id,
             json.dumps(before, ensure_ascii=False) if before is not None else None,
             json.dumps(after, ensure_ascii=False) if after is not None else None,
             source, 1 if forced else 0, now_iso()))
        return cid

    def _row(self, table, row_id):
        r = self.conn.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone()
        return dict(r) if r else None

    def _idem_get(self, key):
        if not key:
            return None
        row = self.conn.execute(
            "SELECT result_json, created_at FROM idempotency WHERE key=?", (key,)).fetchone()
        if not row:
            return None
        if datetime.now(LOCAL) - datetime.fromisoformat(row["created_at"]) > timedelta(hours=24):
            self.conn.execute("DELETE FROM idempotency WHERE key=?", (key,))
            self.conn.commit()
            return None
        result = json.loads(row["result_json"])
        if isinstance(result, dict):
            result["idempotent_replay"] = True
        return result

    def _idem_put(self, key, result):
        if key and isinstance(result, dict) and result.get("ok"):
            self.conn.execute(
                "INSERT OR REPLACE INTO idempotency(key,result_json,created_at) VALUES (?,?,?)",
                (key, json.dumps(result, ensure_ascii=False), now_iso()))
            self.conn.commit()
        return result

    @staticmethod
    def _ping_days(item, ping_count_after):
        if ping_count_after >= 3:
            return 5
        if item.get("is_blocking_release"):
            return 1
        if item.get("status") == "blocked":
            return 2
        return 3

    # ----- 项目 -----
    def project_create(self, name, code_prefix=None, stage="实施", aliases=None, report_deadline="18:30"):
        pid = uuid4().hex[:12]
        prefix = code_prefix or re.sub(r"[^A-Za-z]", "", name)[:1].upper() or "P"
        ts = now_iso()
        self.conn.execute(
            "INSERT INTO project(id,code_prefix,name,stage,stage_since,status,report_deadline,created_at,updated_at)"
            " VALUES (?,?,?,?,?,'active',?,?,?)",
            (pid, prefix, name, stage, ts, report_deadline, ts, ts))
        self.conn.execute("INSERT INTO stage_log(project_id,stage,started_at) VALUES (?,?,?)", (pid, stage, ts))
        for alias in aliases or []:
            self.conn.execute("INSERT OR IGNORE INTO project_alias VALUES (?,?)", (pid, alias))
        self.conn.commit()
        return ok(self._row("project", pid))

    def project_list(self):
        rows = self.conn.execute("SELECT * FROM project ORDER BY created_at").fetchall()
        return ok([dict(r) for r in rows])

    def project_alias_add(self, project_id, alias):
        if not self._row("project", project_id):
            return err("project_not_found")
        self.conn.execute("INSERT OR IGNORE INTO project_alias VALUES (?,?)", (project_id, alias))
        self.conn.commit()
        return ok({"project_id": project_id, "alias": alias})

    def project_stage_set(self, project_id, stage, note=None):
        proj = self._row("project", project_id)
        if not proj:
            return err("project_not_found")
        if stage not in STAGES:
            return err("invalid_stage", f"阶段须为 {'/'.join(STAGES)}")
        ts = now_iso()
        self.conn.execute("UPDATE stage_log SET ended_at=? WHERE project_id=? AND ended_at IS NULL", (ts, project_id))
        self.conn.execute("INSERT INTO stage_log(project_id,stage,started_at,note) VALUES (?,?,?,?)",
                          (project_id, stage, ts, note))
        self.conn.execute("UPDATE project SET stage=?,stage_since=?,updated_at=? WHERE id=?",
                          (stage, ts, ts, project_id))
        self.conn.commit()
        return ok(self._row("project", project_id))

    def _resolve_alias(self, text):
        rows = self.conn.execute(
            "SELECT project_id, alias FROM project_alias").fetchall()
        hits = {r["project_id"] for r in rows if r["alias"] and r["alias"] in text}
        # 项目名本身也算别名
        for r in self.conn.execute("SELECT id,name FROM project WHERE status='active'"):
            if r["name"] in text:
                hits.add(r["id"])
        return hits

    # ----- 流水记录 -----
    def entry_add(self, text, project_id=None, item_id=None, kind="进展",
                  source="user", source_ref=None, allow_masked=False, idempotency_key=None):
        replay = self._idem_get(idempotency_key)
        if replay:
            return replay
        text = (text or "").strip()
        if not text:
            return err("empty_text")
        red = redact_check(text)
        if red["verdict"] == "block":
            return err("redact_block", "含敏感信息，已拦截未落库，请改述")
        if red["verdict"] == "mask" and not allow_masked:
            return err("redact_mask_required", "疑似患者信息，请脱敏后重发或确认")
        attribution = "inbox"
        if project_id:
            if not self._row("project", project_id):
                return err("project_not_found")
            attribution = "explicit"
        else:
            hits = self._resolve_alias(text)
            if len(hits) == 1:
                project_id = next(iter(hits))
                attribution = "alias_unique"
        wd = work_date_of().isoformat()
        normalized = re.sub(r"\s+", "", text)
        fingerprint = hashlib.sha256(
            f"{project_id or ''}|{normalized}|{wd}".encode()).hexdigest()
        existing = self.conn.execute(
            "SELECT * FROM entry WHERE fingerprint=? AND deleted_at IS NULL", (fingerprint,)).fetchone()
        if existing:
            return self._idem_put(idempotency_key,
                                  ok({**dict(existing), "deduplicated": True}, "重复记录，已去重"))
        due_date, due_text = parse_due(text)
        extracted = {"due_date": due_date, "due_text": due_text}
        eid = uuid4().hex[:12]
        ts = now_iso()
        self.conn.execute(
            "INSERT INTO entry(id,project_id,item_id,kind,raw_text,normalized_text,fingerprint,"
            "source,source_ref,attribution_source,extracted_json,extraction_status,work_date,created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)",
            (eid, project_id, item_id, kind, text, normalized, fingerprint, source,
             json.dumps(source_ref, ensure_ascii=False) if source_ref else None,
             attribution, json.dumps(extracted, ensure_ascii=False), wd, ts))
        self.conn.commit()
        entry = self._row("entry", eid)
        if project_id:
            proj = self._row("project", project_id)
            hint = f"已记入【{proj['name']}】"
        else:
            hint = "未确定归属，已进收件箱，请确认记到哪个项目"
        if red["verdict"] == "warn":
            hint += "（含机构名提醒）"
        return self._idem_put(idempotency_key, ok(entry, hint))

    def entry_list(self, project_id=None, work_date=None, inbox_only=False, limit=100):
        sql = "SELECT * FROM entry WHERE deleted_at IS NULL"
        args = []
        if inbox_only:
            sql += " AND project_id IS NULL"
        elif project_id:
            sql += " AND project_id=?"
            args.append(project_id)
        if work_date:
            sql += " AND work_date=?"
            args.append(work_date)
        sql += " ORDER BY created_at LIMIT ?"
        args.append(limit)
        return ok([dict(r) for r in self.conn.execute(sql, args)])

    def entry_move(self, entry_id, target_project_id):
        entry = self._row("entry", entry_id)
        if not entry:
            return err("entry_not_found")
        if not self._row("project", target_project_id):
            return err("project_not_found")
        before = {"project_id": entry["project_id"]}
        self.conn.execute(
            "UPDATE entry SET project_id=?, attribution_source='manual', edited_at=? WHERE id=?",
            (target_project_id, now_iso(), entry_id))
        cid = self._log_change("entry", entry_id, target_project_id, before,
                               {"project_id": target_project_id})
        self.conn.commit()
        return ok({**self._row("entry", entry_id), "change_id": cid})

    # ----- 事项 -----
    def _next_code(self, project_id, prefix):
        row = self.conn.execute(
            "SELECT COUNT(*) c FROM item WHERE project_id=?", (project_id,)).fetchone()
        n = row["c"] + 1
        while self.conn.execute("SELECT 1 FROM item WHERE project_id=? AND code=?",
                                (project_id, f"{prefix}-{n:03d}")).fetchone():
            n += 1
        return f"{prefix}-{n:03d}"

    def item_create(self, project_id, title, kind="problem", owner_side=None,
                    waiting_on=None, due_date=None, due_text=None,
                    is_blocking_release=False, next_action=None, source_entry_id=None,
                    idempotency_key=None):
        replay = self._idem_get(idempotency_key)
        if replay:
            return replay
        if redact_check(" ".join(str(x) for x in (title, waiting_on, next_action) if x))["verdict"] == "block":
            return err("redact_block", "含敏感信息，已拦截未落库，请改述")
        proj = self._row("project", project_id)
        if not proj:
            return err("project_not_found")
        if due_date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due_date):
            return err("invalid_due_date", "due_date 须为 ISO 日期，歧义表达放 due_text")
        iid = uuid4().hex[:12]
        ts = now_iso()
        code = self._next_code(project_id, proj["code_prefix"])
        next_ping = work_date_of().isoformat() if waiting_on else None
        self.conn.execute(
            "INSERT INTO item(id,project_id,code,title,kind,status,owner_side,waiting_on,"
            "due_date,due_text,is_blocking_release,next_action,source_entry_id,last_touch_at,"
            "next_ping_at,created_at,updated_at) VALUES (?,?,?,?,?,'todo',?,?,?,?,?,?,?,?,?,?,?)",
            (iid, project_id, code, title, kind, owner_side, waiting_on, due_date, due_text,
             1 if is_blocking_release else 0, next_action, source_entry_id, ts,
             next_ping, ts, ts))
        self.conn.commit()
        return self._idem_put(idempotency_key, ok(self._row("item", iid)))

    def item_list(self, project_id, status=None, include_closed=False):
        sql = "SELECT * FROM item WHERE project_id=? AND merged_into_id IS NULL"
        args = [project_id]
        if status:
            sql += " AND status=?"
            args.append(status)
        elif not include_closed:
            sql += " AND status!='closed'"
        sql += " ORDER BY is_blocking_release DESC, due_date IS NULL, due_date, created_at"
        items = []
        for r in self.conn.execute(sql, args):
            item = dict(r)
            subs = self.conn.execute(
                "SELECT status, COUNT(*) c FROM checklist_item WHERE item_id=? GROUP BY status",
                (item["id"],)).fetchall()
            total = sum(s["c"] for s in subs)
            done = sum(s["c"] for s in subs if s["status"] == "done")
            item["checklist_progress"] = f"{done}/{total}" if total else None
            items.append(item)
        return ok(items)

    def item_set_status(self, item_id, status, note=None, force=False, waiting_on=None,
                        idempotency_key=None):
        replay = self._idem_get(idempotency_key)
        if replay:
            return replay
        item = self._row("item", item_id)
        if not item:
            return err("item_not_found")
        if status not in ITEM_STATUSES:
            return err("invalid_status")
        if status not in TRANSITIONS[item["status"]] and item["status"] != status:
            if not (force and note):
                return err("invalid_transition",
                           f"{item['status']} 不能直接到 {status}，强制需 force+note")
        if status == "blocked" and not (waiting_on or item["waiting_on"] or note):
            return err("blocked_needs_waiting_on", "阻塞必须说明等谁或卡在哪")
        if status == "closed" and item["status"] == "todo" and not note:
            return err("closed_needs_reason", "取消事项须填原因")
        before = {"status": item["status"], "waiting_on": item["waiting_on"]}
        ts = now_iso()
        reopen = item["reopen_count"] + (1 if item["status"] == "closed" and status == "doing" else 0)
        if status in ("blocked", "waiting"):
            next_ping = item["next_ping_at"]
            if not next_ping or next_ping[:10] < work_date_of().isoformat():
                next_ping = work_date_of().isoformat()
        elif status in ("resolved", "closed"):
            next_ping = None
        else:
            next_ping = item["next_ping_at"]
        self.conn.execute(
            "UPDATE item SET status=?, waiting_on=COALESCE(?,waiting_on), reopen_count=?,"
            " closed_reason=CASE WHEN ?='closed' THEN ? ELSE closed_reason END,"
            " done_at=CASE WHEN ? IN ('resolved','closed') THEN ? ELSE done_at END,"
            " next_ping_at=?, last_touch_at=?, updated_at=? WHERE id=?",
            (status, waiting_on, reopen, status, note, status, ts, next_ping, ts, ts, item_id))
        cid = self._log_change("item", item_id, item["project_id"], before,
                               {"status": status}, forced=force)
        self.conn.commit()
        return self._idem_put(idempotency_key,
                              ok({**self._row("item", item_id), "change_id": cid}))

    def item_merge(self, item_id, into_id):
        item, target = self._row("item", item_id), self._row("item", into_id)
        if not item or not target:
            return err("item_not_found")
        if item["project_id"] != target["project_id"]:
            return err("cross_project_merge", "不能跨项目合并")
        self.conn.execute("UPDATE item SET merged_into_id=?, updated_at=? WHERE id=?",
                          (into_id, now_iso(), item_id))
        self.conn.execute("UPDATE entry SET item_id=? WHERE item_id=?", (into_id, item_id))
        self.conn.commit()
        return ok(self._row("item", into_id))

    def checklist_add(self, item_id, names, owner_side=None):
        item = self._row("item", item_id)
        if not item:
            return err("item_not_found")
        ts = now_iso()
        base = self.conn.execute(
            "SELECT COALESCE(MAX(sort_order),0) m FROM checklist_item WHERE item_id=?",
            (item_id,)).fetchone()["m"]
        created = []
        for i, name in enumerate(names, start=1):
            cid = uuid4().hex[:12]
            self.conn.execute(
                "INSERT INTO checklist_item(id,project_id,item_id,name,owner_side,status,"
                "sort_order,created_at,updated_at) VALUES (?,?,?,?,?,'todo',?,?,?)",
                (cid, item["project_id"], item_id, name, owner_side, base + i, ts, ts))
            created.append(self._row("checklist_item", cid))
        self.conn.commit()
        return ok(created)

    def checklist_set_status(self, checklist_id, status, blocked_on=None):
        sub = self._row("checklist_item", checklist_id)
        if not sub:
            return err("checklist_not_found")
        if status not in CHECKLIST_STATUSES:
            return err("invalid_status")
        ts = now_iso()
        self.conn.execute(
            "UPDATE checklist_item SET status=?, blocked_on=?,"
            " completed_at=CASE WHEN ?='done' THEN ? ELSE NULL END, updated_at=? WHERE id=?",
            (status, blocked_on, status, ts, ts, checklist_id))
        if status == "blocked":
            self.conn.execute(
                "UPDATE item SET last_touch_at=?, updated_at=?,"
                " next_ping_at=CASE WHEN next_ping_at IS NULL OR substr(next_ping_at,1,10)<?"
                " THEN ? ELSE next_ping_at END WHERE id=?",
                (ts, ts, work_date_of().isoformat(), work_date_of().isoformat(), sub["item_id"]))
        else:
            self.conn.execute("UPDATE item SET last_touch_at=?, updated_at=? WHERE id=?",
                              (ts, ts, sub["item_id"]))
        self.conn.commit()
        return ok(self._row("checklist_item", checklist_id))

    def checklist_list(self, item_id):
        return ok([dict(r) for r in self.conn.execute(
            "SELECT * FROM checklist_item WHERE item_id=? ORDER BY sort_order", (item_id,))])

    # ----- 提醒与催办 -----
    def today_list(self, on_date=None, project_id=None, limit=5):
        today = on_date or work_date_of().isoformat()
        sql = ("SELECT i.*, p.name project_name FROM item i JOIN project p ON p.id=i.project_id"
               " WHERE i.merged_into_id IS NULL AND i.status NOT IN ('resolved','closed')"
               " AND p.status='active'")
        args = []
        if project_id:
            sql += " AND i.project_id=?"
            args.append(project_id)
        rows = [dict(r) for r in self.conn.execute(sql, args)]
        candidates = []
        for it in rows:
            reasons = []
            if it["is_blocking_release"]:
                reasons.append("阻塞上线")
            if it["due_date"] and it["due_date"] < today:
                reasons.append(f"逾期{(date.fromisoformat(today)-date.fromisoformat(it['due_date'])).days}天")
            elif it["due_date"] == today:
                reasons.append("今日到期")
            if it["next_ping_at"] and it["next_ping_at"][:10] <= today:
                reasons.append("该催办")
            if it["status"] in ("blocked", "waiting"):
                reasons.append("阻塞/等待中")
            blocked_subs = self.conn.execute(
                "SELECT COUNT(*) c FROM checklist_item WHERE item_id=? AND status='blocked'",
                (it["id"],)).fetchone()["c"]
            if blocked_subs:
                reasons.append(f"子项阻塞{blocked_subs}个")
            if reasons:
                it["reasons"] = reasons
                candidates.append(it)
        def rank(it):
            overdue = 0
            if it["due_date"] and it["due_date"] < today:
                overdue = (date.fromisoformat(today) - date.fromisoformat(it["due_date"])).days
            return (-it["is_blocking_release"], -overdue, it["due_date"] or "9999")
        candidates.sort(key=rank)
        inbox_rows = self.conn.execute(
            "SELECT work_date FROM entry WHERE project_id IS NULL AND deleted_at IS NULL"
            " ORDER BY work_date").fetchall()
        inbox_oldest_age = None
        if inbox_rows:
            inbox_oldest_age = (date.fromisoformat(today)
                                - date.fromisoformat(inbox_rows[0]["work_date"])).days
        return ok({
            "date": today,
            "items": candidates[:limit],
            "truncated_count": max(0, len(candidates) - limit),
            "all_ids": [c["id"] for c in candidates],
            "inbox_count": len(inbox_rows),
            "inbox_oldest_age_days": inbox_oldest_age,
            "inbox_needs_attention": bool(inbox_oldest_age is not None and inbox_oldest_age >= 10),
        })

    def ping_due(self, on_date=None, project_id=None):
        today = on_date or work_date_of().isoformat()
        sql = ("SELECT i.*, p.name project_name FROM item i JOIN project p ON p.id=i.project_id"
               " WHERE i.merged_into_id IS NULL AND i.status NOT IN ('resolved','closed')"
               " AND i.next_ping_at IS NOT NULL AND substr(i.next_ping_at,1,10)<=?")
        args = [today]
        if project_id:
            sql += " AND i.project_id=?"
            args.append(project_id)
        items = []
        for r in self.conn.execute(sql, args):
            it = dict(r)
            it["escalate"] = it["ping_count"] >= 3
            items.append(it)
        return ok(items)

    def ping_sent(self, item_id, idempotency_key=None):
        replay = self._idem_get(idempotency_key)
        if replay:
            return replay
        item = self._row("item", item_id)
        if not item:
            return err("item_not_found")
        days = self._ping_days(item, item["ping_count"] + 1)
        next_ping = (work_date_of() + timedelta(days=days)).isoformat()
        ts = now_iso()
        self.conn.execute(
            "UPDATE item SET ping_count=ping_count+1, next_ping_at=?, last_touch_at=?, updated_at=? WHERE id=?",
            (next_ping, ts, ts, item_id))
        self.conn.commit()
        return self._idem_put(idempotency_key, ok(self._row("item", item_id)))

    # ----- 报表 -----
    def report_build(self, project_id, kind="daily", on_date=None, template_name=None,
                     idempotency_key=None):
        replay = self._idem_get(idempotency_key)
        if replay:
            return replay
        proj = self._row("project", project_id)
        if not proj:
            return err("project_not_found")
        day = on_date or work_date_of().isoformat()
        if kind == "weekly":
            end = date.fromisoformat(day)
            start = (end - timedelta(days=6)).isoformat()
            entries = [dict(r) for r in self.conn.execute(
                "SELECT * FROM entry WHERE project_id=? AND deleted_at IS NULL"
                " AND work_date BETWEEN ? AND ? ORDER BY created_at", (project_id, start, day))]
            period = (start, day)
        else:
            entries = [dict(r) for r in self.conn.execute(
                "SELECT * FROM entry WHERE project_id=? AND deleted_at IS NULL AND work_date=?"
                " ORDER BY created_at", (project_id, day))]
            period = (day, day)
        open_items = self.item_list(project_id)["data"]
        blocked = [i for i in open_items if i["status"] in ("blocked", "waiting")]
        # 按 entry.kind 分到六段式对应章节，未知类型默认今日完成
        buckets = {"metrics": [], "done": [], "acceptance": [], "risk": [], "plan": []}
        kind_map = {"业务数据": "metrics", "metrics": "metrics",
                    "问题": "risk", "风险": "risk", "problem": "risk", "risk": "risk",
                    "验收": "acceptance", "acceptance": "acceptance",
                    "计划": "plan", "明日计划": "plan", "plan": "plan"}
        sentences = []
        for e in entries:
            bucket = kind_map.get(e["kind"], "done")
            buckets[bucket].append(e["raw_text"])
            sentences.append({"text": e["raw_text"], "entry_id": e["id"],
                              "entry_text_snapshot": e["raw_text"], "source": "entry"})
        risk_texts = list(buckets["risk"])
        for i in blocked:
            text = (f"{i['code']} {i['title']}：{STATUS_LABELS.get(i['status'], i['status'])}，"
                    f"等待{i['waiting_on'] or '待明确'}")
            risk_texts.append(text)
            sentences.append({"text": text, "entry_id": None,
                              "entry_text_snapshot": None, "source": "tool"})
        acceptance_items = [i for i in open_items if i["kind"] == "acceptance"]
        acceptance_texts = list(buckets["acceptance"])
        for i in acceptance_items:
            text = f"{i['title']}（{STATUS_LABELS.get(i['status'], i['status'])}）"
            acceptance_texts.append(text)
            sentences.append({"text": text, "entry_id": None,
                              "entry_text_snapshot": None, "source": "tool"})
        plan_texts = list(buckets["plan"])
        for i in open_items:
            if i["next_action"] and i["next_action"] not in plan_texts:
                plan_texts.append(i["next_action"])
                sentences.append({"text": i["next_action"], "entry_id": None,
                                  "entry_text_snapshot": None, "source": "tool"})
        template_hash = None
        if template_name:
            tpath = self.data_dir / "templates" / Path(template_name).name
            if tpath.exists():
                template_hash = hashlib.sha256(tpath.read_bytes()).hexdigest()
        weekly = kind == "weekly"
        title = "病理实施周报" if weekly else "病理实施日报"
        date_label = f"{period[0]} 至 {period[1]}" if weekly else day
        summary = (f"{'本周' if weekly else '今日'}记录 {len(entries)} 条，"
                   f"未闭环事项 {len(open_items)} 项，其中阻塞/等待 {len(blocked)} 项。"
                   "业务运行数据与小结措辞待人工确认。")
        sentences.append({"text": summary, "entry_id": None,
                          "entry_text_snapshot": None, "source": "tool"})
        lines = [f"【{title}】{date_label}｜{proj['name']}", "",
                 f"一、{'本周' if weekly else '当日'}业务运行数据"]
        if buckets["metrics"]:
            lines += buckets["metrics"]
        else:
            lines += ["病理申请：【待补充】", "标本登记：【待补充】",
                      "报告发放 / 签发：【待补充】",
                      f"{'本周' if weekly else '当日'}新增使用科室：【待补充】"]
        lines += ["", f"二、{'本周' if weekly else '今日'}完成"]
        lines += [f"{n}. {t}" for n, t in enumerate(buckets["done"], 1)] or ["暂无记录"]
        lines += ["", "三、项目验收"]
        lines += [f"{n}. {t}" for n, t in enumerate(acceptance_texts, 1)] or ["暂无"]
        lines += ["", "四、问题与风险"]
        lines += [f"{n}. {t}" for n, t in enumerate(risk_texts, 1)] or ["无"]
        lines += ["", f"五、{'下周' if weekly else '明日'}计划"]
        lines += [f"{n}. {t}" for n, t in enumerate(plan_texts, 1)] or ["【待补充】"]
        lines += ["", f"六、{'本周' if weekly else '今日'}小结", summary]
        body = "\n".join(lines) + "\n"
        prev = self.conn.execute(
            "SELECT * FROM report WHERE project_id=? AND kind=? AND date=? ORDER BY version DESC LIMIT 1",
            (project_id, kind, day)).fetchone()
        version = (prev["version"] + 1) if prev else 1
        rid = uuid4().hex[:12]
        ts = now_iso()
        if prev and prev["status"] == "draft":
            self.conn.execute("UPDATE report SET status='superseded' WHERE id=?", (prev["id"],))
        self.conn.execute(
            "INSERT INTO report(id,project_id,kind,date,period_start,period_end,version,"
            "supersedes_id,status,template_name,template_hash,body_md,created_at)"
            " VALUES (?,?,?,?,?,?,?,?,'draft',?,?,?,?)",
            (rid, project_id, kind, day, period[0], period[1], version,
             prev["id"] if prev else None, template_name, template_hash, body, ts))
        for seq, s in enumerate(sentences, start=1):
            self.conn.execute(
                "INSERT INTO report_sentence VALUES (?,?,?,?,?,?)",
                (rid, seq, s["text"], s["entry_id"], s["entry_text_snapshot"], s["source"]))
            if s["entry_id"]:
                self.conn.execute("INSERT OR IGNORE INTO entry_report VALUES (?,?)", (s["entry_id"], rid))
        self.conn.commit()
        return self._idem_put(idempotency_key, ok(self._row("report", rid)))

    def report_set_status(self, report_id, status):
        report = self._row("report", report_id)
        if not report:
            return err("report_not_found")
        allowed = {"draft": {"confirmed", "void"}, "confirmed": {"sent", "void", "draft"}}
        if status not in allowed.get(report["status"], set()):
            return err("invalid_transition", f"{report['status']} 不能到 {status}")
        ts = now_iso()
        if status == "sent":
            self.conn.execute(
                "UPDATE report SET status='superseded' WHERE project_id=? AND kind=? AND date=?"
                " AND status='sent' AND id!=?",
                (report["project_id"], report["kind"], report["date"], report_id))
            self.conn.execute("UPDATE report SET status='sent', sent_at=? WHERE id=?", (ts, report_id))
            out = self.data_dir / "reports" / f"{report['date']}-{report['kind']}-{report_id}.md"
            out.write_text(report["body_md"], encoding="utf-8")
        else:
            self.conn.execute("UPDATE report SET status=? WHERE id=?", (status, report_id))
        self.conn.commit()
        return ok(self._row("report", report_id))

    # ----- 导出与交付物 -----
    def export_items(self, project_id, fmt="xlsx", status=None, include_closed=True):
        proj = self._row("project", project_id)
        if not proj:
            return err("project_not_found")
        items = self.item_list(project_id, status=status, include_closed=include_closed)["data"]
        headers = ["编号", "问题", "类型", "状态", "责任方", "等待对象", "子项进度",
                   "到期日", "上次跟进", "下一步"]
        rows = []
        redacted = 0
        for i in items:
            vals = [i["code"], i["title"], i["kind"], i["status"], i["owner_side"] or "—",
                    i["waiting_on"] or "—", i["checklist_progress"] or "—",
                    i["due_date"] or i["due_text"] or "—",
                    (i["last_touch_at"] or "")[:10] or "—", i["next_action"] or "—"]
            clean_vals = []
            for v in vals:
                clean, hits = redact_text(str(v))
                redacted += hits
                clean_vals.append(clean)
            rows.append(clean_vals)
        max_updated = max((i["updated_at"] for i in items), default="")
        stamp = datetime.now(LOCAL).strftime("%Y%m%d%H%M%S")
        safe_name = re.sub(r"[\\/:*?\"<>|\\s]+", "-", proj["name"]).strip("-") or "project"
        path = self.data_dir / "exports" / f"{safe_name}-问题清单-{stamp}.{fmt}"
        meta = (f"项目：{proj['name']} 生成：{now_iso()} 条目：{len(rows)} "
                f"max_updated_at：{max_updated} redacted_count：{redacted}")
        if fmt == "md":
            lines = [f"# {proj['name']} 问题清单", "", meta, "",
                     "| " + " | ".join(headers) + " |",
                     "|" + "---|" * len(headers)]
            lines += ["| " + " | ".join(str(v) for v in r) + " |" for r in rows]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        elif fmt == "csv":
            buf = io.StringIO()
            buf.write(f"# {meta}\n")
            writer = csv.writer(buf)
            writer.writerow(headers)
            writer.writerows(rows)
            path.write_text(buf.getvalue(), encoding="utf-8-sig")
        elif fmt == "xlsx":
            try:
                from openpyxl import Workbook
            except ImportError:
                return err("openpyxl_missing", "xlsx 导出需要 openpyxl，可先用 csv/md")
            wb = Workbook()
            ws = wb.active
            ws.title = "问题清单"
            ws.append([meta])
            ws.append(headers)
            for r in rows:
                ws.append(r)
            wb.save(path)
        else:
            return err("invalid_format")
        return ok({"path": str(path), "count": len(rows), "redacted_count": redacted,
                   "max_updated_at": max_updated})

    def compose_deliverable(self, project_id, period_start=None, period_end=None):
        proj = self._row("project", project_id)
        if not proj:
            return err("project_not_found")
        end = period_end or work_date_of().isoformat()
        start = period_start or (proj["stage_since"] or "")[:10] or end
        items = self.item_list(project_id, include_closed=True)["data"]
        in_period = [i for i in items if start <= i["created_at"][:10] <= end]
        closed = [i for i in items if i["done_at"] and start <= i["done_at"][:10] <= end]
        open_items = [i for i in items if i["status"] not in ("resolved", "closed")]
        metrics = {
            "period_start": start, "period_end": end, "stage": proj["stage"],
            "new_items": len(in_period), "closed_items": len(closed),
            "open_items": len(open_items),
            "blocked_items": len([i for i in open_items if i["status"] in ("blocked", "waiting")]),
        }
        gaps = ["风险判断", "对外承诺", "责任划分", "结论表述"]
        lines = [f"# {proj['name']} 阶段交付物草稿", "",
                 f"阶段：{proj['stage']}（{start} 至 {end}）", "",
                 f"本期新增问题 {metrics['new_items']} 项，关闭 {metrics['closed_items']} 项，"
                 f"未闭环 {metrics['open_items']} 项，其中阻塞/等待 {metrics['blocked_items']} 项。",
                 "", "## 未闭环清单"]
        lines += [f"- {i['code']} {i['title']}（{i['status']}，等待{i['waiting_on'] or '待明确'}）"
                  for i in open_items] or ["- 无"]
        lines += ["", "## 需人工填写"]
        lines += [f"- 【待补充：{g}】" for g in gaps]
        return ok({"metrics": metrics, "gaps": gaps, "body_md": "\n".join(lines) + "\n"})

    # ----- 钉钉推送（A 档） -----
    def push_outbound(self, report_id, webhook_url=None, secret=None, send=False, confirm_repeat=False):
        report = self._row("report", report_id)
        if not report:
            return err("report_not_found")
        if report["status"] not in ("confirmed", "sent"):
            return err("report_not_confirmed", "只能推送已确认的报表快照")
        proj = self._row("project", report["project_id"])
        already = self.conn.execute(
            "SELECT COUNT(*) c FROM push_log WHERE report_id=? AND version=? AND result='sent'",
            (report_id, report["version"])).fetchone()["c"]
        if already and send and not confirm_repeat:
            return err("already_pushed", "同一版本已推送，重复推送需确认")
        # 密钥只从环境变量或数据目录 secrets.json（权限须 600）读取，不走命令行参数
        if send and (not webhook_url or not secret):
            secrets_path = self.data_dir / "secrets.json"
            if secrets_path.exists():
                if secrets_path.stat().st_mode & 0o077:
                    return err("secrets_permissions", "secrets.json 权限须为 600")
                try:
                    secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    return err("secrets_invalid", "secrets.json 无法解析")
                webhook_url = webhook_url or secrets.get("dingtalk_webhook_url")
                secret = secret or secrets.get("dingtalk_webhook_secret")
        content = f"【{proj['name']}】\n{report['body_md']}"
        # 长消息按行分片，避免单条超限
        chunks, current = [], ""
        for line in content.splitlines(keepends=True):
            if len((current + line).encode()) > 18000 and current:
                chunks.append(current); current = line
            else:
                current += line
        if current:
            chunks.append(current)
        if not send:
            return ok({"dry_run": True, "payload_preview": content[:500],
                       "bytes": len(content.encode()), "chunks": len(chunks)})
        if not webhook_url:
            return err("webhook_missing", "在数据目录 secrets.json 配置 dingtalk_webhook_url")
        results = []
        for chunk in chunks:
            payload = {"msgtype": "markdown",
                       "markdown": {"title": f"{proj['name']} 报表", "text": chunk}}
            url = webhook_url
            if secret:
                ts_ms = str(int(time.time() * 1000))
                digest = hmac.new(secret.encode(), f"{ts_ms}\n{secret}".encode(),
                                  hashlib.sha256).digest()
                sign = urllib.parse.quote_plus(base64.b64encode(digest))
                sep = "&" if "?" in url else "?"
                url = f"{url}{sep}timestamp={ts_ms}&sign={sign}"
            req = urllib.request.Request(
                url, data=json.dumps(payload).encode(), method="POST",
                headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    results.append(resp.read().decode("utf-8", "replace")[:500])
                status = "sent"
            except Exception as exc:
                results.append(str(exc)[:500]); status = "failed"
            self.conn.execute(
                "INSERT INTO push_log(report_id,version,channel,target,msg_key,sent_at,result)"
                " VALUES (?,?,?,?,?,?,?)",
                (report_id, report["version"], "dingtalk_webhook", "group", None, now_iso(), status))
            if status == "failed":
                break
        self.conn.commit()
        result = " | ".join(results)
        return ok({"result": status, "response": result, "chunks": len(chunks)}) if status == "sent" else err("push_failed", result)

    # ----- undo / doctor / backup -----
    def undo(self, change_id):
        row = self.conn.execute("SELECT * FROM change_log WHERE change_id=?", (change_id,)).fetchone()
        if not row:
            return err("change_not_found")
        if row["undone_at"]:
            return err("already_undone")
        age = datetime.now(LOCAL) - datetime.fromisoformat(row["created_at"])
        if age > timedelta(hours=24):
            return err("undo_window_expired", "超过 24 小时只能反向操作")
        before = json.loads(row["before_json"] or "{}")
        entity, entity_id = row["entity"], row["entity_id"]
        if entity == "item" and "status" in before:
            self.conn.execute("UPDATE item SET status=?, waiting_on=?, updated_at=? WHERE id=?",
                              (before["status"], before.get("waiting_on"), now_iso(), entity_id))
        elif entity == "entry" and "project_id" in before:
            referenced = self.conn.execute(
                "SELECT COUNT(*) c FROM entry_report WHERE entry_id=?", (entity_id,)).fetchone()["c"]
            if referenced:
                return err("referenced", "已被报表引用，不能 undo")
            self.conn.execute("UPDATE entry SET project_id=?, edited_at=? WHERE id=?",
                              (before["project_id"], now_iso(), entity_id))
        else:
            return err("undo_unsupported")
        self.conn.execute("UPDATE change_log SET undone_at=? WHERE change_id=?", (now_iso(), change_id))
        self.conn.commit()
        return ok({"change_id": change_id, "undone": True})

    def backup(self):
        stamp = datetime.now(LOCAL).strftime("%Y%m%d%H%M%S")
        dest = self.data_dir / "backups" / f"pis-{stamp}.db"
        self.conn.execute("VACUUM INTO ?", (str(dest),))
        check = sqlite3.connect(dest).execute("PRAGMA integrity_check").fetchone()[0]
        return ok({"path": str(dest), "integrity": check})

    def doctor(self):
        version = self.conn.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"]
        backups = sorted((self.data_dir / "backups").glob("pis-*.db"))
        inbox = self.conn.execute(
            "SELECT COUNT(*) c FROM entry WHERE project_id IS NULL AND deleted_at IS NULL").fetchone()["c"]
        integrity = self.conn.execute("PRAGMA integrity_check").fetchone()[0]
        return ok({
            "data_dir": str(self.data_dir), "schema_version": version,
            "expected_schema_version": SCHEMA_VERSION, "integrity": integrity,
            "projects": self.conn.execute("SELECT COUNT(*) c FROM project").fetchone()["c"],
            "inbox_count": inbox,
            "latest_backup": backups[-1].name if backups else None,
            "dingtalk_ingest_enabled": False,
        })
