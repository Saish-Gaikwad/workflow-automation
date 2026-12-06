"""SQLite-backed audit trail for analyses, findings, state changes, and actions."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import uuid

from .notifications import valid_email


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connect():
    configured = os.getenv("WORKFLOW_DB_PATH")
    project_root = Path(__file__).resolve().parents[1]
    path = Path(configured) if configured else project_root / "instance" / "workflow_history.sqlite3"
    if not path.is_absolute():
        path = project_root / path
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS runs (
            id TEXT PRIMARY KEY, source TEXT NOT NULL, source_key TEXT NOT NULL,
            status TEXT NOT NULL, as_of TEXT, total_tasks INTEGER DEFAULT 0,
            affected_records INTEGER DEFAULT 0, total_issues INTEGER DEFAULT 0,
            project_health TEXT, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, event_type TEXT NOT NULL,
            entity_type TEXT NOT NULL, entity_key TEXT, detail_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at DESC);
        CREATE TABLE IF NOT EXISTS task_state (
            source_key TEXT NOT NULL, task_key TEXT NOT NULL, task_id TEXT, task TEXT,
            employee TEXT, project TEXT, status TEXT, progress TEXT, priority TEXT,
            deadline TEXT, last_run_id TEXT, active INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL, PRIMARY KEY (source_key, task_key)
        );
        CREATE TABLE IF NOT EXISTS actions (
            id TEXT PRIMARY KEY, run_id TEXT NOT NULL, recipient TEXT, employee TEXT,
            subject TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL,
            approved_by TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
    """)
    return conn


@contextmanager
def _session():
    conn = _connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _event(conn, run_id, event_type, entity_type, entity_key, detail):
    conn.execute(
        "INSERT INTO events(run_id,event_type,entity_type,entity_key,detail_json,created_at) VALUES(?,?,?,?,?,?)",
        (run_id, event_type, entity_type, str(entity_key or ""), json.dumps(detail, ensure_ascii=False), _now()),
    )


def record_failure(source, message):
    run_id, when = uuid.uuid4().hex, _now()
    source_key = hashlib.sha256(str(source).encode()).hexdigest()
    with _session() as conn:
        conn.execute("INSERT INTO runs(id,source,source_key,status,created_at) VALUES(?,?,?,?,?)",
                     (run_id, str(source), source_key, "failed", when))
        _event(conn, run_id, "analysis_failed", "run", run_id, {"error": str(message)[:1000]})
    return run_id


def record_analysis(result, source):
    run_id, when = uuid.uuid4().hex, _now()
    source = str(source or "Uploaded task data")
    source_key = hashlib.sha256(source.encode("utf-8")).hexdigest()
    with _session() as conn:
        conn.execute("""INSERT INTO runs(id,source,source_key,status,as_of,total_tasks,affected_records,total_issues,
                       project_health,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                     (run_id, source, source_key, "complete", result["as_of"], result["total_tasks"],
                      result["affected_records"], result["total_issues"], result["project_health"], when))
        _event(conn, run_id, "analysis_completed", "run", run_id,
               {"total_tasks": result["total_tasks"], "affected_records": result["affected_records"],
                "total_issues": result["total_issues"], "project_health": result["project_health"]})
        prior = {row["task_key"]: row for row in conn.execute(
            "SELECT * FROM task_state WHERE source_key=? AND active=1", (source_key,)).fetchall()}
        current = {}
        for row in result["rows"]:
            key = str(row["task_key"])
            current[key] = row
            old = prior.get(key)
            status = row.get("normalized_status") or "missing"
            if old and old["status"] != status:
                _event(conn, run_id, "task_status_changed", "task", key,
                       {"task_id": row.get("task_id"), "task": row.get("task"), "employee": row.get("employee"),
                        "from": old["status"], "to": status})
            conn.execute("""INSERT INTO task_state(source_key,task_key,task_id,task,employee,project,status,progress,
                           priority,deadline,last_run_id,active,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(source_key,task_key) DO UPDATE SET task_id=excluded.task_id,task=excluded.task,
                           employee=excluded.employee,project=excluded.project,status=excluded.status,
                           progress=excluded.progress,priority=excluded.priority,deadline=excluded.deadline,
                           last_run_id=excluded.last_run_id,active=1,updated_at=excluded.updated_at""",
                         (source_key, key, row.get("task_id"), row.get("task"), row.get("employee"), row.get("project"),
                          status, row.get("progress"), row.get("normalized_priority"), row.get("deadline"),
                          run_id, 1, when))
        for key, old in prior.items():
            if key not in current:
                _event(conn, run_id, "task_removed_from_tracker", "task", key,
                       {"task_id": old["task_id"], "task": old["task"], "employee": old["employee"]})
                conn.execute("UPDATE task_state SET active=0,updated_at=? WHERE source_key=? AND task_key=?",
                             (when, source_key, key))
        for finding in result["findings"]:
            _event(conn, run_id, "issue_detected", "issue", f"{finding['row']}:{finding['type']}", finding)
    return run_id


def create_followups(result, run_id):
    selected = [f for f in result["findings"] if f["type"] == "overdue" or f["severity"] == "Critical"]
    grouped = {}
    for finding in selected:
        email_value = (finding.get("employee_email") or "").strip()
        recipient = email_value if valid_email(email_value) else ""
        key = recipient.lower() if recipient else f"unaddressed:{finding['row']}:{finding['type']}"
        grouped.setdefault(key, {"recipient": recipient, "employee": finding.get("employee"), "findings": []})["findings"].append(finding)
    created = []
    with _session() as conn:
        for group in grouped.values():
            items = group["findings"]
            employee = group["employee"] or "Unassigned owner"
            subject = f"Workflow follow-up: {len(items)} overdue/critical item(s)"
            body_lines = [f"Hello {employee},", "", "The task tracker identified these items for follow-up:", ""]
            for finding in items:
                body_lines.append(f"- Row {finding['row']}: {finding['task'] or 'Unnamed task'} "
                                  f"[{finding['severity']}] — {finding['message']} "
                                  f"Recommended action: {finding['recommendation']}")
            body_lines += ["", f"Source analysis: {run_id}", "This reminder was generated by the Workflow Automation Agent."]
            action_id, when = uuid.uuid4().hex, _now()
            status = "pending_approval" if group["recipient"] else "needs_recipient"
            conn.execute("INSERT INTO actions(id,run_id,recipient,employee,subject,body,status,created_at,updated_at) "
                         "VALUES(?,?,?,?,?,?,?,?,?)",
                         (action_id, run_id, group["recipient"], employee, subject, "\n".join(body_lines), status, when, when))
            _event(conn, run_id, "notification_created", "action", action_id,
                   {"recipient": group["recipient"] or None, "employee": employee, "status": status,
                    "finding_rows": [f["row"] for f in items]})
            created.append(_action_dict(conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()))
    return created


def _action_dict(row):
    return dict(row) if row else None


def get_action(action_id):
    with _session() as conn:
        return _action_dict(conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone())


def list_actions(limit=50):
    with _session() as conn:
        return [_action_dict(row) for row in conn.execute(
            "SELECT * FROM actions ORDER BY created_at DESC LIMIT ?", (max(1, min(int(limit), 200)),)).fetchall()]


def list_history(limit=50):
    with _session() as conn:
        runs = [dict(row) for row in conn.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()]
        events = []
        for row in conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall():
            item = dict(row)
            item["detail"] = json.loads(item.pop("detail_json"))
            events.append(item)
        return {"runs": runs, "events": events}


def approve_action(action_id, approved_by):
    with _session() as conn:
        action = conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        if not action:
            return None
        if action["status"] not in {"pending_approval", "failed"}:
            raise ValueError(f"Action cannot be approved from status '{action['status']}'.")
        when = _now()
        conn.execute("UPDATE actions SET status='approved',approved_by=?,updated_at=? WHERE id=?",
                     (approved_by, when, action_id))
        _event(conn, action["run_id"], "notification_approved", "action", action_id,
               {"approved_by": approved_by, "recipient": action["recipient"]})
        return _action_dict(conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone())


def reject_action(action_id, rejected_by, reason):
    with _session() as conn:
        action = conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        if not action:
            return None
        if action["status"] not in {"pending_approval", "failed", "needs_recipient"}:
            raise ValueError(f"Action cannot be rejected from status '{action['status']}'.")
        when = _now()
        conn.execute("UPDATE actions SET status='rejected',approved_by=?,updated_at=? WHERE id=?",
                     (rejected_by, when, action_id))
        _event(conn, action["run_id"], "notification_rejected", "action", action_id,
               {"rejected_by": rejected_by, "reason": reason})
        return _action_dict(conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone())


def finish_action(action_id, success, detail=None):
    with _session() as conn:
        action = conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        if not action:
            return None
        status, event = ("sent", "notification_sent") if success else ("failed", "notification_failed")
        when = _now()
        conn.execute("UPDATE actions SET status=?,updated_at=? WHERE id=?", (status, when, action_id))
        _event(conn, action["run_id"], event, "action", action_id,
               {"recipient": action["recipient"], "detail": detail or ""})
        return _action_dict(conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone())


def record_approval_failure(action_id, message):
    with _session() as conn:
        action = conn.execute("SELECT run_id FROM actions WHERE id=?", (action_id,)).fetchone()
        if action:
            _event(conn, action["run_id"], "approval_failed", "action", action_id, {"error": str(message)[:1000]})
